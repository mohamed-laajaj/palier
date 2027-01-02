# Palier

[English](../../README.md) · [Guides](GUIDES.md) · [Historique](CHANGELOG.md) · [Migration](MIGRATION.md) · [Conteneur et notices](DEPLOYMENT.md)

Créez une application de données en Python. Palier monte un graphe réactif par session. Quand une valeur change, seuls les résultats qui en dépendent sont actualisés. Le serveur Rust fournit les vues, les tableaux et les téléchargements.

![Tableau de bord ventes Palier généré depuis un fichier CSV](../assets/sales-app.png)

## Installation

Utilisez un environnement virtuel avec Python 3.11 ou plus récent :

```sh
python -m pip install palier
palier demo
```

`palier demo` lance immédiatement une application de démonstration interactive depuis le paquet de base (sans cloner le dépôt ni installer d’extra). Pour lire un fichier CSV, Parquet ou un tableau Polars (notamment le gabarit `sales` ci-dessous), installez l’extra `data` :

```sh
python -m pip install "palier[data]"
```

Les paquets binaires pour macOS (Apple silicon), Windows (x86-64), Linux (manylinux x86-64) et Linux ARM64 (manylinux aarch64) incluent le serveur Rust. Pour compiler depuis les sources, installez Rust puis lancez :

```sh
git clone --branch v1.3.0 --depth 1 https://github.com/mohamed-laajaj/palier.git
cd palier
python -m pip install ".[data,duckdb,plotly]"
```

Arrow est fourni avec le paquet de base. Ajoutez `data` pour Polars, `duckdb` pour le SQL local, `postgres` ou `bigquery` pour l’entrepôt correspondant, `bigquery-storage` pour Storage Read et `plotly` pour les figures Plotly. `remote` reste un alias des dépendances DuckDB.

Consultez les [dépendances des modèles et de Plotly](EXAMPLES.md) pour lancer `palier init --template sales`, créer des figures ou utiliser Plotly Express.

## Première application

Enregistrez ce fichier sous `app.py` (ou générez-le avec `palier init mon_app`) :

```python
import palier as p

p.page(title="Devis", locale="fr")
p.title("Simulateur de devis")
quantity = p.slider("Quantité", 1, 100, 4, key="n")
price = p.number("Prix unitaire (€)", 25, min=0)
total = p.derived(lambda: quantity() * price())
p.metric("Montant", total, format="EUR")
```

Lancez `palier run app.py`. Passez la quantité à 7 : le montant atteint **175,00 €** sans recréer le titre ni les contrôles. Sur la boucle locale, `palier run --inspect app.py` montre les dépendances recalculées.

## Utiliser votre propre fichier CSV

Avec `palier[data]` installé, créez le gabarit ventes :

```sh
palier init mes_ventes --template sales
```

Déposez votre fichier CSV à côté de `mes_ventes/app.py` (par exemple `ventes.csv` avec les colonnes `region,product,sales`), remplacez la ligne d’exemple `sales = p.data(...)` par `sales = p.data("ventes.csv")` (vous pouvez ajouter `p.bar(orders, x="product", y="sales", agg="sum")`), puis lancez :

```sh
palier run mes_ventes/app.py
```

Pour exporter un rapport HTML autonome sur un périmètre filtré :

```sh
palier export html mes_ventes/app.py --param region=Nord --param product=A --strict -o rapport.html
```

## Langue et présentation

Par défaut, Palier s’ouvre en anglais, même avec un navigateur français. Pour lancer les exemples en français, créez un fichier `palier.toml` à côté des scripts :

```toml
[ui]
locale = "fr-FR"
theme = "contrast"
```

La page est prioritaire. Utilisez `p.locale()` pour vos libellés. Les valeurs des données, les clés, les requêtes SQL et les réponses des modèles ne sont pas traduites. Les thèmes sont `default`, `contrast`, `editorial` ou un fichier CSS. [Palier Studio](STUDIO.md) permet d’essayer puis d’enregistrer un thème.

## Utilisation

- Lisez les signaux dans `@p.derived` pour un calcul ou `@p.view` pour la structure. Utilisez `p.query` et `p.stream` pour lire, `p.command` pour écrire. [Guide du moteur](REACTIVITY.txt).
- `p.navigation` et `p.tabs(..., lazy=True)` démontent les panneaux quittés, sauf avec `keep_alive=True`. Dans ce cas, les panneaux visités sont conservés et suspendus.
- Utilisez `p.code`, `p.progress`, `p.image`, `p.expander` et `p.input(..., secret=True)` en complément des graphiques, indicateurs et formulaires.
- `p.table(..., row_key="id")` donne une sélection stable. `p.download(..., data=table.filtered)` reprend la recherche et le tri du tableau (avec `safe_formulas=True` en CSV et `excel_types="native"` en XLSX), ou accepte des octets/chaînes bruts avec `filename=`. [Grandes tables SQL](REMOTE_TABLES.md). [Types de cellules XLSX](REPORTS.md).
- Les sessions vivent dans la mémoire du serveur et ne sont pas répliquées entre instances : utilisez une instance dimensionnée avec `--workers` ou configurez l’affinité de session sur votre répartiteur de charge. [Exploitation](OPERATIONS.md).
- `p.chat` délègue les réponses à votre fonction. Les démos utilisent des calculs et des flux simulés, sans fournisseur requis. [Guide du chat](CHAT.md).

```sh
palier demo
palier init mon_app --template quote
palier run mon_app/app.py
palier theme mon_app/app.py
palier theme -o editeur.html
palier export html mon_app/app.py --param n=7 --strict -o devis.html
palier docs --llm
palier docs --json
```

Vous venez de Streamlit ou Shiny for Python ? Consultez le [guide de transition](FROM_STREAMLIT_SHINY.md).

L’export HTML crée une session anonyme et embarque les données affichées, les graphiques natifs, les polices et les figures Plotly utilisées. Il ne lance pas les commandes et ne reprend pas une conversation ouverte. Vérifiez le contenu avant diffusion. [Limites de confiance](THREAT_MODEL.md).

## Exemples disponibles dans les sources

Dans le dépôt, lancez `palier run examples/reactive/<fichier>`. La roue n’installe pas ces scripts. Toutes les données sont fictives.

| Exemples | Parcours | Option |
|---|---|---|
| `app.py`, `reservations.py` | Devis et réservation concurrente dans SQLite | Base |
| `sales.py`, `retail.py`, `exploration.py` | CSV, filtres en cascade et onglets | `data` |
| `sales_channels.py`, `charts.py` | [Huit graphiques natifs](CHARTS.md) et vues liées | `data` |
| `billing_dashboard.py`, `account_portfolio.py` | 500 000 factures, détail et fichiers | `data` |
| `billing_comparison.py`, `revenue_investigation.py` | Isoler le changement de rattachement d’Island à Central en août | `data` |
| `orders_sql.py` | Trois millions de commandes générées | `duckdb` |
| `chat.py`, `chat_actions.py`, `chat_history.py` | Devis, confirmations et historique local | Base |
| `chat_analytics.py`, `chat_integrations.py`, `chat_sales.py` | Tableaux, flux simulés et calcul SQL | `data` ; `duckdb` pour les ventes |

Pour contribuer, consultez [CONTRIBUTING.md](../../CONTRIBUTING.md), installez `python -m pip install -e ".[dev,postgres,bigquery,plotly]"` puis lancez `bash scripts/devloop.sh --full`. Pour construire les distributions : `uv run --no-project tools/native/build_wheel.py`. Les tests de navigateur nécessitent Playwright, Chromium et WebKit.

[Compatibilité](COMPATIBILITY.md) · [Exploitation](OPERATIONS.md) · [Dimensionnement](SIZING.md) · [Dépendances](DEPENDENCIES.md) · [Erreurs applicatives](ERRORS.md) · [Configuration d’exécution](CONFIGURATION.md)
