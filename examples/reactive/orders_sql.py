"""Three million simulated orders, no source file or remote service.

Install the duckdb extra, then run: palier run examples/reactive/orders_sql.py
"""

import palier as p

french = p.locale().startswith("fr")

p.page(title=("Commandes SQL" if french else "SQL orders"))
p.title(("Commandes SQL" if french else "SQL orders"))
minimum = p.select(
    ("Montant minimum (€)" if french else "Minimum amount (€)"),
    [0, 100, 500, 900],
    key="threshold",
    url="min",
)

source = p.sql.duckdb(database=":memory:")
orders = p.sql.query(
    source,
    """
    SELECT i AS id, 'Order-' || i AS label, i % 1000 AS amount
    FROM range(?) AS units(i)
    """,
    params=[3_000_000],
)
dataset_view = orders.where(amount=p.gte(minimum))

p.metric(("Commandes retenues" if french else "Selected orders"), dataset_view.count())
table = p.table(dataset_view, remote=True, row_key="id", key="orders")
p.metric(("Sélection" if french else "Selection"), p.derived(lambda: len(table.selection().keys)))
p.download(("Exporter la vue" if french else "Export view"), data=table.filtered, format="csv")
