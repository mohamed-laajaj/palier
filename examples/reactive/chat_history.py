"""Local history: open another thread during an answer, then restart Palier."""

from pathlib import Path

import palier as p

french = p.locale().startswith("fr")

p.page(title=("Carnet des ateliers" if french else "Workshop log"), layout="wide")
p.title(("Carnet des ateliers" if french else "Workshop log"))
p.markdown(
    (
        "Lancez une analyse, puis ouvrez une autre conversation pendant le calcul. Branchez une réponse pour explorer une autre piste sans modifier le fil d’origine."
        if french
        else "Start an analysis and open another conversation while it runs. Branch from an answer to explore another idea without editing the original thread."
    )
)

register = p.chat_store(Path(__file__).with_suffix(".palier.sqlite3"))
bot = p.chat(
    ("Analyses de fréquentation" if french else "Attendance analysis"),
    key="assistant",
    store=register,
    height=560,
    suggestions=[
        ("Comparer les ateliers de Lille" if french else "Compare workshops in Lille"),
        ("Examiner les places à Lyon" if french else "Check seats in Lyon"),
    ],
    placeholder=(
        "Posez une question sur Lille ou Lyon…" if french else "Ask a question about Lille or Lyon…"
    ),
)


@bot.block
def summary(city: str, registered: int, capacity: int):
    with p.metrics():
        p.metric(("Inscrits" if french else "Bookings"), registered)
        p.metric(("Places disponibles" if french else "Available seats"), capacity - registered)
        p.metric(("Remplissage" if french else "Occupancy"), f"{registered / capacity:.0%}".replace("%", " %" if french else "%"))
    show = p.toggle(("Afficher le détail" if french else "Show details"), key="detail")

    @p.view
    def precision():
        if show():
            p.text(
                (
                    f"{city} : {registered} inscriptions pour {capacity} places."
                    if french
                    else f"{city} : {registered} bookings for {capacity} seats."
                )
            )


@bot.on_message()
def reply(turn: p.ChatTurn):
    questions = [str(m["content"]) for m in turn.messages if m["role"] == "user"]
    city = "Lille"
    for question in questions:
        for name in ("Lille", "Lyon"):
            if name.lower() in question.lower():
                city = name
    registered, capacity = {"Lille": (34, 40), "Lyon": (21, 30)}[city]
    yield (
        f"**{city}** · Question {len(questions)} de ce fil. "
        if french
        else f"**{city}** · Question {len(questions)} in this thread. "
    )
    turn.status(("Calcul des places disponibles…" if french else "Calculating available seats…"))
    if turn.cancel_token.wait(3):  # Local simulation, no network request.
        return
    yield (
        f"Il reste **{capacity - registered} places** pour le prochain atelier."
        if french
        else f"There are **{capacity - registered} seats** left in the next workshop."
    )
    overview_text = (
        f"{city} · {registered} inscrits sur {capacity} places · {capacity - registered} disponibles"
        if french
        else f"{city} · {registered} booked out of {capacity} seats · {capacity - registered} available"
    )
    yield turn.block(summary, city=city, registered=registered, capacity=capacity, summary=overview_text)
    turn.source(
        ("Registre des ateliers" if french else "Workshop register"),
        detail=(f"{city} · données fictives" if french else f"{city} · sample data"),
    )
