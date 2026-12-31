import palier as p

p.page(title=('Ventes en boutique' if p.locale().startswith("fr") else 'Retail sales'), layout="wide")
sales = p.data("retail.csv")
with p.filters(('Ventes en boutique' if p.locale().startswith("fr") else 'Retail sales'), subtitle=('Automne 2026 · données simulées' if p.locale().startswith("fr") else 'Autumn 2026 · sample data')):
    month = p.select(('Mois' if p.locale().startswith("fr") else 'Month'), sales.distinct("month"), value="November")
    channels = p.select(('Canal' if p.locale().startswith("fr") else 'Channel'), sales.distinct("channel"), multiple=True)
dataset_view = sales.where(month=month, channel=channels)
revenue = dataset_view.sum("revenue")
orders = dataset_view.sum("orders")
with p.metrics():
    p.metric(('Chiffre d’affaires' if p.locale().startswith("fr") else 'Revenue'), revenue, format="EUR")
    p.metric(('Commandes' if p.locale().startswith("fr") else 'Orders'), orders)
    p.metric(('Articles vendus' if p.locale().startswith("fr") else 'Items sold'), dataset_view.sum("items"))
    p.metric(('Panier moyen' if p.locale().startswith("fr") else 'Average order'), p.derived(lambda: revenue() / orders() if orders() else None), format="EUR")
with p.analysis():
    p.line(dataset_view, x="day", y="revenue", title=('Chiffre d’affaires par jour (€)' if p.locale().startswith("fr") else 'Daily revenue (€)'))
    cities = p.bar(dataset_view, x="city", y="revenue", title=('CA par ville (€)' if p.locale().startswith("fr") else 'Revenue by city (€)'), horizontal=True, order="value", select="city")
p.title(('Détail des ventes par ville' if p.locale().startswith("fr") else 'Sales details by city'), level=2)
p.table(dataset_view.where(city=cities.selection).select("city", "day", "revenue", "orders", "items", "channel"))
