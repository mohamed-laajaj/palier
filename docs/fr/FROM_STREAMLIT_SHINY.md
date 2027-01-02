# Venir de Streamlit ou Shiny for Python

[English](../FROM_STREAMLIT_SHINY.md) · [Guides](GUIDES.md) · [Guide du moteur](REACTIVITY.txt) · [Modèles](EXAMPLES.md)

Palier monte votre script Python **une seule fois par session** pour construire un graphe réactif. Quand l’utilisateur bouge un curseur ou change un filtre, seules les sorties qui dépendent de ce signal se recalculent — sans réexécuter tout le fichier, sans `st.session_state` manuel et sans chaîne de build JavaScript.

Voici les correspondances essentielles. La référence complète des 10 recettes est maintenue dans la [version anglaise](../FROM_STREAMLIT_SHINY.md).

## Correspondances rapides

| Besoin | Streamlit / Shiny | Palier |
|---|---|---|
| Valeur calculée | Rerun complet / `@reactive.calc` | `@p.derived` |
| Affichage conditionnel | `if` en haut de script / `@render.ui` | `@p.view` |
| CSV + filtres en cascade | `pd.read_csv` + listes recalculées | `p.data("sales.csv")` + `.distinct()` |
| Table formatée + Excel | `st.dataframe(column_config=...)` + `to_excel` | `p.table(..., columns=...)` + `p.download(data=t.filtered)` |
| Cross-filtering graphique | Callbacks manuels | `p.bar(..., select=...)` + `chart.filtered` |
| Lecture lente / cache | `@st.cache_data` / `ExtendedTask` | `@p.query(inputs=..., ttl=...)` |
| Action d’écriture fiable | `if st.button(...)` | `@p.command` + `args=(...)` + `ctx.intent_id` |
| Grande table SQL | `LIMIT` manuel en RAM | `p.table(sql_data, remote=True, row_key="id")` |
| Rapport figé partageable | Capture ou script séparé | `palier export html app.py --strict` |

## Exemple complet (filtres en cascade, graphique lié et tableau formaté)

```python
import palier as p

sales = p.data("sales.csv")
region = p.select("Région", sales.distinct("region"), key="region")
scoped = sales.where(region=region)

p.metric("Chiffre d’affaires", scoped.sum("revenue"), format="EUR")
by_product = p.bar(scoped, x="product", y="revenue", agg="sum", select="product", format="EUR")
table = p.table(
    by_product.filtered,
    columns={"revenue": {"label": "CA", "format": "euro"}},
)
p.download("Exporter XLSX", data=table.filtered, format="xlsx", excel_types="native")
```

Pour essayer Palier immédiatement sans cloner le dépôt :

```sh
palier demo
```
