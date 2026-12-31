"""Quote questions. Answers are calculated locally, without a model or API key."""

import asyncio

import palier as p

french = p.locale().startswith("fr")

p.page(title=("Devis · Conversation" if french else "Quote · Chat"))
p.title(("Préparer un devis" if french else "Create a quote"))
p.markdown(
    (
        "Simulation locale, sans modèle externe. Les prix sont fictifs."
        if french
        else "Local simulation with sample prices. No external model."
    )
)

with p.grid(3, min_width=210):
    quantity = p.number(("Quantité" if french else "Quantity"), 12, min=1, key="quantity")
    price = p.number(("Prix unitaire HT (€)" if french else "Unit price before tax (€)"), 25, min=1)
    p.metric(("Total HT" if french else "Subtotal"), p.derived(lambda: quantity() * price()), format="EUR")

bot = p.chat(
    ("Questions sur le devis" if french else "Quote questions"),
    key="assistant",
    placeholder=(
        "Demandez le détail du calcul ou le montant TTC…"
        if french
        else "Ask for the calculation or the total including tax…"
    ),
    suggestions=[
        ("Comment est calculé le total ?" if french else "How is the total calculated?"),
        ("Quel est le montant TTC ?" if french else "What is the total including tax?"),
    ],
    attachments=True,
)


@bot.on_message(capture={"quantity": quantity, "price": price})
async def answer(turn: p.ChatTurn, quantity: int, price: int):
    amount = quantity * price
    yield (
        f"Pour **{quantity} articles** à **{price} € HT** l’unité :\n\n"
        if french
        else f"For **{quantity} items** at **{price} €** each before tax:\n\n"
    )
    await asyncio.sleep(0.2)
    if "ttc" in turn.text.lower() or "including tax" in turn.text.lower():
        yield ("| Montant | EUR |\n|---|---:|\n" if french else "| Amount | EUR |\n|---|---:|\n")
        if french:
            yield f"| Hors taxes | {amount:.2f} |\n| TVA simulée (20 %) | {amount * 0.2:.2f} |\n".replace(
                ".", ","
            )
            yield f"| **Total TTC** | **{amount * 1.2:.2f}** |\n".replace(".", ",")
            return
        yield f"| Before tax | {amount:.2f} |\n| Sample VAT (20%) | {amount * 0.2:.2f} |\n"
        yield f"| **Total including tax** | **{amount * 1.2:.2f}** |\n"
    else:
        yield (
            f"{quantity} × {price} € = **{amount} € HT**.\n"
            if french
            else f"{quantity} × {price} € = **{amount} € before tax**.\n"
        )
    if turn.files:
        yield (
            f"\n{len(turn.files)} fichier(s) reçu(s). Cette démo ne lit pas leur contenu."
            if french
            else f"\n{len(turn.files)} file(s) received. This demo does not read their contents."
        )
