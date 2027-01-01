# Gabarits exécutables et extras requis

[English](../EXAMPLES.md) · [Graphiques](CHARTS.md) · [Dépendances](DEPENDENCIES.md) · [Guide du moteur](REACTIVITY.txt)

L’installation de base de `palier` reste minimale (`pyarrow>=26.0.1` seul, sans `numpy` ni `polars`). Les gabarits Polars et Plotly Express demandent des extras explicites afin de ne pas alourdir les environnements simples avec NumPy ou Polars.

## Gabarits d’amorçage (`palier init`)

`palier init <dossier> --template <nom>` crée `<dossier>/app.py` hors ligne et refuse d’écraser un fichier existant. La commande n’installe aucun paquet automatiquement.

| Gabarit | Commande d’installation minimale | Précision |
|---|---|---|
| `quote` (défaut) | `python -m pip install palier` | Fonctionne sur l’installation de base (`pyarrow>=26.0.1`, sans `numpy`). |
| `async` | `python -m pip install palier` | Fonctionne sur l’installation de base (`pyarrow>=26.0.1`, sans `numpy`). |
| `sales` | `python -m pip install "palier[data]"` | Utilise `polars>=1` (vérifié dès `polars==1.0.0`, sans `numpy`). Démarre avec des données d’exemple en mémoire et bascule sur un fichier local en remplaçant `p.data(...)` par `p.data("sales.csv")`. Si `polars` est absent lors de `palier init`, la commande affiche la ligne d’installation requise avant `palier run`. |

## Figures Plotly (`p.plotly`)

`palier[plotly]` déclare `plotly>=5` sans imposer `numpy` ni `pandas`. Les dictionnaires bruts et `plotly.graph_objects` fonctionnent sur toute la plage `plotly>=5` (y compris au plancher `5.0.0`) sans `numpy`.

L’extra `plotly[express]` et la prise en charge d’Arrow/Polars sans `pandas` (via Narwhals) n’existent dans Plotly qu’à partir de **`plotly>=6`**. Comme `pyarrow>=26.0.1` exige NumPy 2 dès que NumPy est présent, associez `plotly[express]>=6` à `numpy>=2` :

| Usage | Commande bornée minimale | Précision |
|---|---|---|
| Dictionnaire Plotly brut | `python -m pip install "palier[plotly]"` | Fonctionne dès `plotly>=5` (plancher `5.0.0`) sans `numpy` ni `pandas`. |
| `plotly.graph_objects` | `python -m pip install "palier[plotly]"` | Fonctionne dès `plotly>=5` (plancher `5.0.0`) sans `numpy` ni `pandas`. |
| `plotly.express` avec Arrow | `python -m pip install "palier[plotly]" "plotly[express]>=6" "numpy>=2"` | Utilise `pyarrow.table(...)` (Arrow est dans la base `palier`, sans `pandas`). |
| `plotly.express` avec Polars | `python -m pip install "palier[data,plotly]" "plotly[express]>=6" "numpy>=2"` | Utilise `polars.DataFrame(...)` (sans `pandas`). |
| `plotly.express` avec dicts/listes bruts | `python -m pip install "palier[plotly]" "plotly[express]>=6" "numpy>=2" "pandas>=2.2.2"` | Sous `plotly>=6`, `px.*` exige `pandas` pour des dictionnaires ou listes bruts. Sous `plotly 5.22–5.24`, l’extra `[express]` n’existe pas et `pandas>=2.2.2` + `numpy>=2` doivent être installés explicitement (`plotly 5.0.0` Express est incompatible avec `numpy>=2`). |

### Exemple minimal en dictionnaire brut (`palier[plotly]`, `plotly>=5`)

```python
import palier as p

p.plotly({"data": [{"type": "bar", "x": ["A", "B"], "y": [2, 5]}],
          "layout": {"height": 420}})
```

### Exemple minimal `plotly.graph_objects` (`palier[plotly]`, `plotly>=5`)

```python
import palier as p
import plotly.graph_objects as go

fig = go.Figure(go.Bar(x=["A", "B"], y=[2, 5]))
fig.update_layout(height=420)
p.plotly(fig)
```

### Exemple minimal `plotly.express` (`palier[plotly]` + `plotly[express]>=6` + `numpy>=2`)

```python
import palier as p
import plotly.express as px
import pyarrow as pa

rows = pa.table({"x": ["A", "B"], "y": [2, 5]})
p.plotly(px.bar(rows, x="x", y="y", height=420))
```
