import palier as p

french = p.locale().startswith("fr")

p.page(title=("Ventes" if french else "Sales"), layout="wide")
p.title("Ventes" if french else "Sales")
sales = p.data("sales.csv")
region = p.select(("Région" if french else "Region"), sales.distinct("region"))
dataset_view = sales.where(region=region)
p.metric(("Chiffre d’affaires" if french else "Revenue"), dataset_view.sum("revenue"), format="EUR")
p.metric(("Commandes" if french else "Orders"), dataset_view.count())
p.bar(dataset_view, x="product", y="revenue", agg="sum")
p.table(dataset_view)
