"""Cascading filters and lazy tabs over sales.csv."""

import palier as p

french = p.locale().startswith("fr")

p.page(title=("Explorer les ventes" if french else "Explore sales"))
p.title(("Explorer les ventes" if french else "Explore sales"))
sales = p.data("sales.csv")

with p.grid(2):
    region = p.select(("Région" if french else "Region"), sales.distinct("region"), key="region")
    sector = sales.where(region=region)
    product = p.select(("Produit" if french else "Product"), sector.distinct("product"), key="product")

orders = sector.where(product=product)
summary_view, detail = p.tabs(["Synthèse", "Commandes"] if french else ["Summary", "Orders"], lazy=True, key="tab")


@summary_view
def indicators():
    p.metric(("Chiffre d’affaires" if french else "Revenue"), orders.sum("revenue"), format="EUR")
    compare = p.toggle(("Comparer les produits" if french else "Compare products"), key="chart")

    @p.view
    def comparison():
        if compare():
            p.bar(sector, x="product", y="revenue", agg="sum")


@detail
def units():
    p.table(orders)
