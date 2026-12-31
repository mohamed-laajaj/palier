"""Trace a billing change back to individual invoices. palier run billing_comparison.py"""

import palier as p
from billing_metrics import METRICS, compare, invoice_date, integer, amount
from functools import partial
from sample_invoices import MONTHS, demo_file

french = p.locale().startswith("fr")

integer = partial(integer, french=french)
amount = partial(amount, french=french)
if french:
    METRICS = dict(
        zip(
            METRICS,
            ("Chiffre d’affaires", "Clients facturés", "Unités vendues", "Unités retournées"),
            strict=True,
        )
    )

p.page(title="Facturation" if french else "Billing", layout="wide")
source = p.data(demo_file())
region = p.state(p.Selection())


@p.derived
def subtitle():
    if region():
        return (
            f"**Région : {region().keys[0]}** · données simulées"
            if french
            else f"**Region: {region().keys[0]}** · sample data"
        )
    return "Facturation · 500\u202f000 factures simulées" if french else "Billing · 500,000 sample invoices"


with p.filters("Billing", subtitle=subtitle):
    month = p.select(("Période" if french else "Period"), MONTHS, key="month", url="month")
    base = p.state(MONTHS[-1])
    reference = p.select(
        ("Référence" if french else "Reference"),
        lambda: [m for m in MONTHS if m != month()],
        bind=base,
        key="ref",
        url="ref",
    )
    segment = p.select("Segment", ["All", "Retail", "Wholesale"], key="segment", url="segment")

# Only committed actions affect scope, never a hover.
measure = p.state("revenue")
day = p.state(p.Selection())
priority = p.state(METRICS["revenue"])
views = p.state({})
view_name = p.state("")

totals = source.group_by("month", "invoice_date", "region", "segment").summarize(
    {
        "revenue": p.sum("revenue"),
        "customers": p.count(),
        "units": p.sum("units"),
        "returns": p.sum("returns"),
    }
)


@p.derived
def summary():
    return compare(
        totals.to_polars(),
        month(),
        reference(),
        segment(),
        region().keys[0] if region() else None,
        french=french,
    )


@p.derived
def indicator():
    return METRICS[measure()] + (" (€)" if measure() == "revenue" else "")


@p.derived
def field_name():
    location = region().keys[0] if region() else ("Toutes les régions" if french else "All regions")
    date = (
        (f"jour {day().keys[0]}" if french else f"day {day().keys[0]}")
        if day()
        else ("mois entier" if french else "full month")
    )
    kind = (" · avec retour" if french else " · with returns") if measure() == "returns" else ""
    return f"**{location}** · {date}{kind}"


def monthly_invoices(period):
    @p.derived
    def date():
        if not day():
            return p.ALL
        return invoice_date(period(), day().keys[0]) or []

    return source.where(
        month=period,
        region=region,
        invoice_date=date,
        segment=p.derived(lambda: p.ALL if segment() == "All" else segment()),
        returns=p.derived(lambda: p.gt(0) if measure() == "returns" else p.ALL),
    )


def overview():
    @p.view
    def banner():
        first = priority()
        with p.metrics():
            for key, title in sorted(METRICS.items(), key=lambda item: item[1] != first):
                p.metric(
                    title,
                    p.derived(lambda c=key: summary().period.value(c)),
                    delta=p.derived(lambda c=key: summary().variation(c)),
                    delta_color="inverse" if key == "returns" else "normal",
                    key=key,
                    bind=measure,
                )

    @p.view
    def bounds():
        if summary().reassigned:
            p.callout(p.derived(lambda: summary().warning(measure())), tone="warning")
        if measure() == "returns":
            p.markdown(
                (
                    "Un retour concerne une **unité**, pas nécessairement la perte d’un client."
                    if french
                    else "A return counts one **unit**, not a lost customer."
                )
            )

    series = p.derived(lambda: summary().series(measure()))
    breakdown = p.derived(lambda: summary().contributions(measure()))
    with p.analysis():
        p.line(
            p.data(series),
            x="day",
            color="month",
            y="value",
            reference=p.derived(lambda: reference().split()[0]),
            title=p.derived(
                lambda: (
                    (f"{indicator()} par jour" if french else f"{indicator()} per day")
                    + (f" · {summary().zone}" if summary().zone else "")
                )
            ),
            select="day",
            bind=day,
            key="day",
            height=222,
        )
        bars = p.bar(
            p.data(breakdown),
            x="region",
            y="change",
            order="value",
            horizontal=True,
            title=p.derived(
                lambda: (
                    ("Écart par région" if french else "Change by region")
                    + (" (€)" if measure() == "revenue" else "")
                )
            ),
            select="region",
            bind=region,
            key="region",
            height=222,
        )

    @p.derived
    def open_record():
        values = summary().period.detail(day())
        n = values.get("returns" if measure() == "returns" else "customers", 0)
        if not n:
            if values and measure() == "returns":
                return "Aucun retour · Voir le détail" if french else "No returns · View details"
            return "Aucune facture · Voir le détail" if french else "No invoices · View details"
        return (
            ("Voir la facture" if french else "View invoice")
            if n == 1
            else (f"Voir les {integer(n)} factures" if french else f"View {integer(n)} invoices")
        )

    with p.grid(12):
        with p.grid(1, gap="none", span=8):
            p.markdown(field_name)
            p.markdown(
                p.derived(
                    lambda: (
                        summary().point(measure(), day().keys[0])
                        if day()
                        else (
                            "La région filtre les indicateurs et la courbe. Le jour cible uniquement les factures."
                            if french
                            else "Region filters metrics and the line. Day filters invoices only."
                        )
                    )
                )
            )
        p.page_link("Invoices", label=open_record, span=4)

    p.title(p.derived(lambda: f"Contributions · {indicator()}"), level=2)
    p.markdown(p.derived(lambda: summary().reading(measure(), breakdown())))
    p.table(breakdown, highlight=bars, searchable=False, height=252, key="contributions")


@p.command
def remove(condition):
    if condition in ("region", "all"):
        region.set(p.Selection())
    if condition in ("day", "all"):
        day.set(p.Selection())
    if condition == "all":
        month.set(MONTHS[0])
        base.set(MONTHS[-1])
        segment.set("All")
        measure.set("revenue")
        priority.set(METRICS["revenue"])


def invoice_rows():
    # Always open the current analysis month from the overview.
    with p.grid(12, align="center"):
        date = p.select(
            ("Mois à détailler" if french else "Month to inspect"),
            lambda: [month(), reference()],
            key="side",
            span=3,
        )
        units = monthly_invoices(date)

        @p.derived
        def total():
            current = summary().period if date() == month() else summary().reference
            values = current.detail(day())
            if not values:
                return "Aucune facture" if french else "No invoices"
            return f"{METRICS[measure()]} · {amount(values[measure()], measure())}"

        with p.grid(1, gap="none", span=6):
            p.title(total, level=2)
            p.markdown(field_name)
        p.page_link("Overview", label=("Retour au pilotage" if french else "Back to overview"), span=3)

    @p.view
    def filters():
        if region() or day():
            with p.grid(2):
                if region():
                    p.button(
                        (f"Région : {region().keys[0]}  ×" if french else f"Region: {region().keys[0]}  ×"),
                        command=remove,
                        args=("region",),
                    )
                if day():
                    p.button(
                        (f"Jour : {day().keys[0]}  ×" if french else f"Day: {day().keys[0]}  ×"),
                        command=remove,
                        args=("day",),
                    )
        if day() and not invoice_date(date(), day().keys[0]):
            p.callout(
                (
                    f"Le jour {day().keys[0]} n’existe pas en {date().lower()}. Retirez le jour pour voir le mois entier."
                    if french
                    else f"Day {day().keys[0]} does not exist in {date().lower()}. Clear the day to see the full month."
                ),
                tone="warning",
            )

    detail = units.select("customer_id", "invoice_date", "segment", "region", "revenue", "units", "returns")
    table = p.table(
        detail, row_key="customer_id", key="invoices", height=428, remember_columns="billing.invoices"
    )
    p.markdown(
        p.derived(
            lambda: (
                f"**Sélection : {len(table.selection())}** · Ouvrez une fiche avec le numéro de client ou Alt + Entrée. Les exports reprennent la recherche et le tri."
                if french
                else f"**Selection: {len(table.selection())}** · Open a record using the customer ID or Alt + Enter. Exports follow the search and sort order."
            )
        )
    )


@p.derived
def context():
    return month(), reference(), segment(), measure(), region(), day(), priority()


@p.command
def save(user_input):
    name = user_input["name"].strip()
    if not name:
        return "Donnez un nom à la vue." if french else "Enter a name for this view."
    if name in views.peek():
        return (
            "Ce nom existe déjà. Choisissez un autre nom."
            if french
            else "That name is already in use. Choose another."
        )
    views.set({**views.peek(), name: context.peek()})
    view_name.set("")
    return None


@p.command
def apply(choice):
    for status, value in zip((month, base, segment, measure, region, day, priority), choice, strict=True):
        status.set(value)


@p.command
def delete(name):
    views.set({n: choice for n, choice in views.peek().items() if n != name})


def preferences():
    p.title(("Ma lecture" if french else "My settings"), level=2)
    with p.grid(12, align="end"):
        p.select(
            ("Premier indicateur" if french else "First metric"),
            list(METRICS.values()),
            bind=priority,
            span=5,
        )
        p.button(
            ("Réinitialiser le pilotage" if french else "Reset overview"),
            command=remove,
            args=("all",),
            span=4,
        )
        p.page_link("Overview", label=("Voir le pilotage" if french else "View overview"), span=3)
    p.markdown(p.derived(lambda: f"**{indicator()}** · {field_name()}"))
    p.title(("Vues de la session" if french else "Session views"), level=2)
    p.markdown(
        (
            "Enregistrez vos périodes, filtres et indicateurs pour les retrouver pendant cette session. Les colonnes des factures restent mémorisées dans ce navigateur."
            if french
            else "Save periods, filters and metrics for this session. Invoice column preferences stay in this browser."
        )
    )
    with p.form(("Enregistrer la vue" if french else "Save view"), on_submit=save, key="save"):
        p.input(
            ("Nom de la vue" if french else "View name"),
            placeholder=("Ex. Gros du Central" if french else "e.g. Central wholesale"),
            max_chars=42,
            key="name",
            bind=view_name,
        )

    @p.view
    def validation():
        if save.result():
            p.callout(save.result(), tone="warning")

    @p.view
    def items_list():
        for title, choice in views().items():
            m, ref, seg, key, location, date, _ = choice
            description = [seg, METRICS[key]]
            if location:
                description.append(location.keys[0])
            if date:
                description.append((f"jour {date.keys[0]}" if french else f"day {date.keys[0]}"))
            with p.grid(12, align="center"):
                with p.grid(1, gap="none", span=7):
                    p.title(title, level=3)
                    p.markdown(" · ".join([f"{m} / {ref}", *description]))
                if context() == choice:
                    p.badge(("Vue active" if french else "Active view"), tone="accent", span=3)
                else:
                    p.button(("Appliquer" if french else "Apply"), command=apply, args=(choice,), span=3)
                p.button(
                    ("Supprimer" if french else "Delete"),
                    command=delete,
                    args=(title,),
                    variant="tertiary",
                    span=2,
                )


p.navigation(
    {"Overview": overview, "Invoices": invoice_rows, "My views": preferences},
    labels={"Overview": "Synthèse", "Invoices": "Factures", "My views": "Mes vues"} if french else None,
)
