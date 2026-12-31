import palier as p

french = p.locale().startswith("fr")

p.page(title=("Devis" if french else "Quote"))
p.title(("Simulateur de devis" if french else "Quote calculator"))
with p.grid(2):
    quantity = p.slider(("Quantité" if french else "Quantity"), 1, 100, 4)
    price = p.number(("Prix unitaire (€)" if french else "Unit price (€)"), 25.0, min=0, step=1)

amount = p.derived(lambda: quantity() * price())
p.metric(("Montant" if french else "Amount"), amount, format="EUR")
