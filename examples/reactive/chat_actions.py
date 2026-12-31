"""Two independent decisions with fictitious, session-local reservations."""

import palier as p

french = p.locale().startswith("fr")

p.page(title=("Suivi des réservations" if french else "Booking tracker"))
region = p.state("France")
cancellations = p.state({})

with p.grid(12):
    p.title(("Suivi des réservations" if french else "Booking tracker"), span=8)
    p.select(
        ("Périmètre" if french else "Scope"), ["France", "North", "South"], bind=region, key="region", span=4
    )


@p.derived
def cancelled():
    return "AT-104" in cancellations().values()


@p.derived
def places():
    total = {"France": 38, "North": 22, "South": 16}[region()]
    return total - 2 if cancelled() and region() != "South" else total


with p.metrics():
    p.metric(("Places réservées" if french else "Seats reserved"), places)
    p.metric(
        ("Dossier AT-104" if french else "Case AT-104"),
        p.derived(
            lambda: (
                ("Annulé" if french else "Cancelled")
                if cancelled()
                else ("Confirmé" if french else "Confirmed")
            )
        ),
    )
    p.metric(("Annulations" if french else "Cancellations"), p.derived(lambda: len(cancellations())))


@p.command
def filter_rows(scope: str):
    region.set(scope)


@p.command
def cancel(case_file: str, *, ctx: p.Context):
    # In production, check permissions and store a unique receipt in the same transaction.
    log = cancellations()
    if not ctx.intent_id:
        raise ValueError(("Identifiant de confirmation manquant." if french else "Missing confirmation ID."))
    if ctx.intent_id in log:
        return
    if case_file != "AT-104" or case_file in log.values():
        raise ValueError(
            ("Ce dossier ne peut plus être annulé." if french else "This booking can no longer be cancelled.")
        )
    cancellations.set({**log, ctx.intent_id: case_file})


bot = p.chat(
    ("Assistant des ateliers" if french else "Workshop assistant"),
    key="assistant",
    height=650,
    suggestions=[("Examiner le dossier AT-104" if french else "Review case AT-104")],
    placeholder=("Que faire du dossier AT-104 ?" if french else "What should I do with case AT-104?"),
)


@bot.on_message(capture={"closed": cancelled})
def reply(turn: p.ChatTurn, closed: bool):
    if closed:
        yield (
            "Le dossier **AT-104** est annulé. Les deux places sont de nouveau disponibles."
            if french
            else "Booking **AT-104** was cancelled. Both seats are available again."
        )
        return
    yield (
        "**AT-104** réserve deux places à Lille. Vous pouvez examiner la région sans annuler le dossier."
        if french
        else "**AT-104** reserves two seats in Lille. You can inspect the region without cancelling the booking."
    )
    yield turn.propose(
        ("Afficher les ateliers du Nord" if french else "Show workshops in the North"),
        command=filter_rows,
        args=("North",),
        key="region",
    )
    yield turn.propose(
        ("Annuler la réservation" if french else "Cancel booking"),
        title=("Dossier AT-104" if french else "Case AT-104"),
        tone="danger",
        detail={"Workshop": ("Céramique · Lille" if french else "Ceramics · Lille"), "Seats released": 2},
        command=cancel,
        args=("AT-104",),
        key="cancellation",
    )
    yield (
        "Chaque décision est indépendante. Régénérer la réponse ne répète pas les actions."
        if french
        else "Each decision is independent. Regenerating the answer does not repeat the actions."
    )
