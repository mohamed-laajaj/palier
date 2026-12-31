"""Distinguish a sales decline from a territory reassignment. palier run revenue_investigation.py"""

import palier as p
from revenue_analysis import VIEWS, TERRITORIES, Investigation, euros, invoice_rows
from billing_metrics import invoice_date, integer
from sample_invoices import MONTHS
from functools import partial

french = p.locale().startswith("fr")

integer = partial(integer, french=french)
euros = partial(euros, french=french)
if french:
    VIEWS = dict(
        zip(VIEWS, ("Écart publié", "Correction de périmètre", "Écart à territoire constant"), strict=True)
    )

p.page(title=("Enquête · Central" if french else "Revenue investigation · Central"), layout="wide")
thresholds = {"All amounts": 0, "€100 or more": 100, "€250 or more": 250, "€500 or more": 500}
threshold = p.state("All amounts")
returns = p.state(False)
reading = p.state("constant")
band = p.state(p.Selection())
day = p.state(p.Selection())
case_file = p.state(())
columns = ("customer_id", "revenue", "territory", "region", "invoice_date", "segment", "units", "returns")


@p.command
def reset():
    threshold.set("All amounts")
    returns.set(False)


@p.derived
def details():
    return threshold() + ((" · Avec retour" if french else " · With returns") if returns() else "")


with p.filters(
    ("Enquête · Central" if french else "Revenue investigation · Central"),
    subtitle=(
        "Facturation · 500\u202f000 factures simulées" if french else "Billing · 500,000 sample invoices"
    ),
) as filters:
    month = p.select(("Période" if french else "Period"), MONTHS, key="month", url="month")
    reference = p.select(
        ("Référence" if french else "Reference"),
        lambda: [m for m in MONTHS if m != month()],
        key="ref",
        url="ref",
    )
    segment = p.select("Segment", ["All", "Retail", "Wholesale"], key="segment", url="segment")
    with filters.more(("Affiner" if french else "Refine"), summary=details):
        p.select(
            ("Montant par facture" if french else "Amount per invoice"),
            list(thresholds),
            bind=threshold,
            key="threshold",
            url="threshold",
        )
        p.toggle(
            ("Avec retour uniquement" if french else "Only invoices with returns"),
            bind=returns,
            key="returns",
            url="returns",
        )
        p.button(
            ("Effacer ces critères" if french else "Clear these filters"), command=reset, variant="tertiary"
        )


# The Central billing region includes Island in August only.
# Use the same invoices for both summary and details.
register = p.data(invoice_rows()).where(region="Central")
source = register.where(
    segment=p.derived(lambda: p.ALL if segment() == "All" else segment()),
    returns=p.derived(lambda: p.gt(0) if returns() else p.ALL),
    **{"revenue": p.derived(lambda: p.gte(thresholds[threshold()]))},
)
totals = source.group_by("month", "invoice_date", "territory", "band").summarize(
    {"invoices": p.count(), "amount": p.sum("revenue")}
)


@p.derived
def summary():
    return Investigation.read(totals.to_polars(), month(), reference(), french=french)


def choice(condition):
    return condition().keys[0] if condition() else None


@p.derived
def field_name():
    label = {
        "reported": ("Central publié" if french else "Central as reported"),
        "correction": (
            "Factures de la zone Island rattachées au Central"
            if french
            else "Island invoices assigned to Central"
        ),
        "constant": ("Central seul" if french else "Central only"),
    }[reading()]
    width = str(choice(band)) if band() else "all sizes"
    if band() and width != "1 unit":
        width += " lignes" if french else " units"
    date = (
        (f"jour {choice(day)}" if french else f"day {choice(day)}")
        if day()
        else ("mois entier" if french else "full month")
    )
    return f"**{label}** · {width} · {date}"


@p.derived
def periods():
    if reading() == "correction" and "August 2026" in (month(), reference()):
        return ["August 2026"]
    return [month(), reference()]


def document_total(period):
    """Count and amount for the same selection as the invoice table."""
    batches = summary().documents(reading(), choice(band), choice(day))
    chosen = [batch for batch in batches if batch.month == period]
    return sum(batch.size for batch in chosen), sum(batch.revenue for batch in chosen)


@p.derived
def evidence():
    size, total = document_total(periods()[0])
    if not size:
        return "Vérifier le périmètre" if french else "Check scope"
    name = ("facture" if french else "invoice") + ("s" if size != 1 else "")
    return (
        f"Voir {integer(size)} {name} · {euros(total)}"
        if french
        else f"View {integer(size)} {name} · {euros(total)}"
    )


def diagnostic():
    with p.metrics():
        for key, title in VIEWS.items():
            p.metric(
                title,
                p.derived(lambda c=key: euros(summary().change(c), True) if summary().entries else "—"),
                delta=p.derived(lambda c=key: summary().caption(c) if summary().entries else None),
                key=key,
                bind=reading,
            )
    p.callout(p.derived(lambda: summary().conclusion()))
    available = p.derived(lambda: bool(summary().documents(reading())))

    @p.view
    def explorer():
        if available():
            decomposition()
        elif summary().entries:
            p.markdown(
                (
                    "Aucune facture reclassée sur ce périmètre. Sélectionnez **Écart publié** ou **Écart à territoire constant**."
                    if french
                    else "No reassigned invoices. Select **Reported change** or **Like-for-like change**."
                )
            )
        else:
            p.button(("Effacer les critères avancés" if french else "Clear advanced filters"), command=reset)


def decomposition():
    @p.derived
    def chart_title():
        subject = {
            "reported": ("Central publié" if french else "Central as reported"),
            "constant": ("Central seul" if french else "Central only"),
            "correction": ("Factures de la zone Island d’août" if french else "August Island invoices"),
        }[reading()]
        group = f" · {choice(band)}" if band() else ""
        return f"{subject}{group} · CA par jour (€)" if french else f"{subject}{group} · Daily revenue (€)"

    trend = p.derived(lambda: summary().trend(reading(), choice(band)))
    contributions = p.derived(lambda: summary().contributions(reading()))
    with p.analysis():
        p.line(
            p.data(trend),
            x="day",
            y="amount",
            color="month",
            reference=p.derived(lambda: None if reading() == "correction" else reference().split()[0]),
            title=chart_title,
            key="day",
            select="day",
            bind=day,
            height=222,
        )
        bars = p.bar(
            p.data(contributions),
            x="band",
            y="change",
            order="value",
            horizontal=True,
            title=p.derived(
                lambda: (
                    ("Correction par tranche (€)" if french else "Adjustment by band (€)")
                    if reading() == "correction"
                    else ("Écart par nombre d’unités (€)" if french else "Change by units sold (€)")
                )
            ),
            key="band",
            select="band",
            bind=band,
            height=222,
        )
    with p.grid(12):
        with p.grid(1, gap="none", span=7):
            p.markdown(field_name)
            p.markdown(
                (
                    "La tranche filtre la courbe et les factures. Le jour filtre seulement les factures."
                    if french
                    else "The band filters the chart and invoices. Day filters invoices only."
                )
            )
        p.page_link("Invoices", label=evidence, span=5)
    p.title(("Contribution des tranches (€)" if french else "Contribution by band (€)"), level=2)
    p.markdown(
        p.derived(
            lambda: (
                (
                    "Les pièces de la zone Island sont retirées d’août. La correction est positive si août sert de référence, négative sinon."
                    if french
                    else "Island invoices are removed from August. The adjustment is positive when August is the baseline and negative otherwise."
                )
                if reading() == "correction"
                else (
                    "Montants par nombre d’unités facturées. L’écart est calculé sur les deux mois entiers."
                    if french
                    else "Amounts by units sold. The change covers both full months."
                )
            )
        )
    )
    p.table(contributions, highlight=bars, searchable=False, key="contributions", height=254)


@p.command
def clear_filter(name):
    (day if name == "day" else band).set(p.Selection())


def documents():
    with p.grid(12, align="center"):
        side = p.select(("Mois détaillé" if french else "Selected month"), periods, key="side", span=3)

        @p.derived
        def total():
            n, value = document_total(side())
            return (
                f"{integer(n)} facture{('s' if n != 1 else '')} · {euros(value)}"
                if french
                else f"{integer(n)} invoice{('s' if n != 1 else '')} · {euros(value)}"
            )

        with p.grid(1, gap="none", span=6):
            p.title(total, level=2)
            p.markdown(field_name)
        p.page_link("Diagnostic", label=("Retour au diagnostic" if french else "Back to analysis"), span=3)

    @p.view
    def restrictions():
        if band() or day():
            with p.grid(2):
                if band():
                    p.button(
                        (f"Tranche : {choice(band)}  ×" if french else f"Band: {choice(band)}  ×"),
                        command=clear_filter,
                        args=("band",),
                    )
                if day():
                    p.button(
                        (f"Jour : {choice(day)}  ×" if french else f"Day: {choice(day)}  ×"),
                        command=clear_filter,
                        args=("day",),
                    )
        if day() and not invoice_date(side(), choice(day)):
            p.callout(
                (
                    f"Le jour {choice(day)} n’existe pas en {side().lower()}. Retirez le jour."
                    if french
                    else f"Day {choice(day)} does not exist in {side().lower()}. Clear the day."
                ),
                tone="warning",
            )
        elif not document_total(side())[0]:
            p.callout(
                (
                    "Aucune facture pour cette sélection. Retirez un filtre ou revenez au diagnostic."
                    if french
                    else "No matching invoices. Clear a filter or return to the analysis."
                )
            )
        elif reading() == "correction":
            p.markdown(
                (
                    "**Région :** rattachement comptable. **Territoire :** origine de la facture avant rattachement."
                    if french
                    else "**Region:** billing location. **Territory:** invoice origin before reassignment."
                )
            )

    detail = source.where(
        month=side,
        territory=p.derived(lambda: TERRITORIES[reading()]),
        band=band,
        invoice_date=p.derived(lambda: (invoice_date(side(), choice(day)) or []) if day() else p.ALL),
    ).select(*columns)
    table = p.table(
        detail, row_key="customer_id", key="documents", height=360, remember_columns="investigation.documents"
    )
    # An empty selection must not include all matching invoices.
    selected = detail.where(customer_id=p.derived(lambda: table.selection().keys)).sum("revenue")
    new_items = p.derived(lambda: set(table.selection().keys).difference(case_file()))

    @p.derived
    def status():
        if not table.selection():
            return (
                "Sélectionnez des lignes pour le dossier. Le numéro de client ouvre la fiche."
                if french
                else "Select rows for the case. Open a record using its customer ID."
            )
        status = (
            ("Déjà au dossier" if french else "Already in case")
            if not new_items()
            else (f"À ajouter : {len(new_items())}" if french else f"To add: {len(new_items())}")
        )
        return (
            f"**Sélection : {euros(selected())}** · {status}"
            if french
            else f"**Selection: {euros(selected())}** · {status}"
        )

    with p.grid(12, align="center"):
        p.markdown(status, span=6)
        p.button(
            ("Ajouter au dossier" if french else "Add to case"),
            command=add,
            args=(table.selection,),
            disabled=lambda: not new_items(),
            key="add",
            span=3,
        )
        p.page_link(
            "Case",
            label=p.derived(
                lambda: f"Dossier ({len(case_file())})" if french else f"Case ({len(case_file())})"
            ),
            span=3,
        )
    p.markdown(
        (
            "Le total précède la recherche. Les exports de la table suivent la recherche et le tri, pas la sélection."
            if french
            else "The total is calculated before search. Exports follow the search and sort order, not the selection."
        )
    )


@p.command
def add(selection):
    # One invoice per customer. Use stable IDs, never row positions.
    case_file.set(tuple(dict.fromkeys((*case_file.peek(), *selection.keys))))


@p.command
def remove(selection):
    removed = set(selection.keys)
    case_file.set(tuple(key for key in case_file.peek() if key not in removed))


def selected_documents():
    p.title(("Dossier de la session" if french else "Session case"), level=2)
    p.markdown(
        (
            "**Hors filtres du diagnostic.** Les factures ajoutées restent ici pendant la session, sans doublons."
            if french
            else "**Independent of the analysis filters.** Added invoices stay here for the session, without duplicates."
        )
    )
    nonempty = p.derived(lambda: bool(case_file()))

    @p.view
    def content():
        if not nonempty():
            p.callout(
                (
                    "Dossier vide. Sélectionnez une ou plusieurs lignes dans Factures, puis « Ajouter au dossier »."
                    if french
                    else "Empty case. Select rows in Invoices and choose “Add to case”."
                )
            )
            p.page_link("Invoices", label=("Choisir des factures" if french else "Choose invoices"))
            return
        batch = register.where(customer_id=case_file).select(*columns)
        total = batch.sum("revenue")
        with p.metrics():
            p.metric(("Factures retenues" if french else "Selected invoices"), batch.count())
            p.metric(("Montant du dossier" if french else "Case amount"), p.derived(lambda: euros(total())))
            p.metric(
                ("Dont factures de la zone Island" if french else "Of which from Island"),
                batch.where(territory="Island").count(),
            )
        table = p.table(batch, row_key="customer_id", key="batch", searchable=False, height=316)
        with p.grid(12, align="center"):
            p.button(
                ("Retirer la sélection" if french else "Remove selection"),
                command=remove,
                args=(table.selection,),
                key="remove",
                disabled=lambda: not table.selection(),
                span=4,
            )
            p.page_link(
                "Invoices", label=("Ajouter d’autres pièces" if french else "Add more invoices"), span=4
            )
            p.page_link(
                "Diagnostic", label=("Retour au diagnostic" if french else "Back to analysis"), span=4
            )


p.navigation(
    {"Diagnostic": diagnostic, "Invoices": documents, "Case": selected_documents},
    labels={"Invoices": "Factures", "Case": "Dossier"} if french else None,
)
