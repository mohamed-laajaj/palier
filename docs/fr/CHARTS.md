# Charts · huit graphiques natifs

[English](../CHARTS.md) · [Accueil](README.md)

Pour suivre les exemples en français, placez `locale = "fr"` dans la section `[ui]` de `palier.toml` à côté des scripts. Les clés et les données de démonstration restent en anglais.

[L’application](../../examples/reactive/charts.py) utilise uniquement les API publiques de Palier, avec des données fictives. Depuis le dépôt équipé de Palier et de Polars :

```sh
palier run examples/reactive/charts.py
palier export html examples/reactive/charts.py --strict -o graphiques.html
```

Pour essayer une charte sans la partager avec les autres exemples, copiez le seul fichier `charts.py` dans un dossier de projet, puis lancez `palier theme chemin/vers/charts.py`. Les graphiques prennent les couleurs de la page, y compris au changement de mode clair/sombre.

## Parcours de lecture

1. **Synthèse.** Le CA de novembre (1 174 000 €) plus les mouvements de décembre (+86 000 €, +35 000 €, −46 000 €, −18 000 €) donne 1 231 000 €. Les quatre produits donnent le même total. La dernière colonne de la matrice explique les 31 000 € au-dessus du budget. Les traits verticaux dans les barres représentent les cibles, pas des plafonds.
2. **Canaux.** Sélectionnez un trimestre dans un des deux graphiques à barres. Ils partagent la même clé, même si les barres ne sont pas dans le même ordre. Le tableau est filtré ; les deux aires gardent l’année entière. La seconde compare les parts, pas les montants.
3. **Factures.** Sélectionnez une classe de l’histogramme, puis une bulle. Le tableau montre la pièce correspondante. Deux clients de même ancienneté restent distincts. La taille représente le nombre d’unités. Ce jeu de 120 factures est indépendant du bilan mensuel.
4. **Limites.** Six noms en bout de courbe, deux jours absents, une cascade qui traverse zéro, des cellules vides et des zéros, des contributions signées et des aires non empilées.

## Lire la variation d’un indicateur

Avec `p.metric(delta=...)`, la flèche suit le signe du premier montant ou de la première durée affichée, en direct et en HTML. Un zéro arrondi (`−0,00 %`), `0:00` et un texte sans nombre initial restent neutres. La flèche descend pour `-0:15` et monte pour `+0h30`. Les deux-points et les unités courtes `d`, `j`, `h`, `min` peuvent séparer les parties d’une durée. Une comparaison comme `0 contre 120` ne change pas le sens. `delta_color="inverse"` inverse les couleurs ; `"off"` supprime la couleur, pas la flèche.

## Choisir une représentation

Les paramètres `y_ref`, `start`, `target` et `size` acceptent les scalaires numériques finis NumPy, y compris ceux issus de pandas. `bins` exige un entier de 1 à 200. Les booléens, tableaux et durées ne sont pas des nombres dans ces paramètres.

| Question | Appel | Clé d’un filtre facultatif |
|---|---|---|
| Comment la mesure évolue-t-elle ? | `p.line(d, x="date", y="revenue", points=True)` | `select="date"` |
| Quelle catégorie pèse le plus ? | `p.bar(d, x="region", y="revenue", color="channel", order="value")` | `select="region"` |
| Quelle est la part de chaque canal ? | `p.area(d, x="month", y="revenue", color="channel", stacked="percent")` | `select="month"` |
| Deux mesures varient-elles ensemble ? | `p.scatter(d, x="month", y="revenue", size="units")` | `select="invoice"`, identifiant unique |
| Comment passer du solde initial au solde final ? | `p.waterfall(d, x="reason", y="change", start=1200)` | `select="reason"` |
| Où se concentrent les écarts ? | `p.heatmap(d, x="month", y="product", value="change")` | `select=("month", "product")` |
| Qui atteint son objectif ? | `p.bullet(d, x="product", y="revenue", target="target")` | `select="product"` |
| Comment se répartissent les montants ? | `p.histogram(d, x="amount", bins=12)` | `select="amount"` |

Un graphique sur `p.data(...)` déclaré avec `select=` renvoie une vue. `vue.filtered` donne les **lignes sources**, pas les valeurs agrégées. `vue.selection` donne le signal des clés typées. Pour une matrice, une clé est un couple (colonne, ligne) ; pour l’histogramme, un triplet (borne basse, borne haute, dernière classe). Préférez `.filtered` pour ne pas reconstruire ces prédicats.

```python
import palier as p

d = p.data([
    {"invoice": "A", "amount": 100, "month": 3},
    {"invoice": "B", "amount": 150, "month": 3},
    {"invoice": "C", "amount": 200, "month": 9},
])
tranche = p.histogram(d, x="amount", bins=2, format="EUR", select="amount")
facture = p.scatter(tranche.filtered, x="month", y="amount", select="invoice",
                    format="EUR", y_ref=150, label="Budget")
p.table(facture.filtered)
```

### Règles de lecture

- **Mesures.** `format="EUR"`, `"USD"`, `"GBP"`, `".2f"`, `"percent"` ou `"0.1%"` ; `unit="kg"` ajoute un suffixe sans convertir la mesure. Un taux est une fraction : 0,025 donne 2,5 %. Le format de l’histogramme porte sur les bornes, pas sur les effectifs.
- **Références.** `y_ref=100_000, label="Budget"` ajoute un seuil à la courbe, à l’aire, aux barres ou au nuage. La plage inclut le seuil. Sur une courbe, `reference="2025"` désigne au contraire une série de comparaison, identifiée par `color=`. Les deux références peuvent être des signaux.
- **Ordre et empilement.** Avec `p.data`, les barres, courbes et aires regroupent par x et couleur. Par défaut, `p.line` et `p.area` trient les axes numériques et temporels par ordre croissant mais conservent l’ordre d’entrée des catégories texte ; `order="data"` préserve l’ordre d’apparition sur les jeux locaux (utilisez `polars.Enum` pour figer un ordre métier même après filtrage). `order="value"` trie les barres par somme algébrique des segments, avant normalisation. `p.metric(..., format=...)` gère `"EUR"`, `"USD"`, `"GBP"`, `"percent"` ou tout spécificateur Python, affiche `NaN` en `"—"` et normalise `-0.0` en `0`. Par défaut, les valeurs positives et négatives s’empilent de part et d’autre du zéro. `stacked=False` juxtapose les barres et superpose les aires depuis zéro. `stacked="percent"` accepte des valeurs non négatives ; le dénominateur est le total initial de la catégorie, même si une série est masquée. Un total nul n’a pas de part calculable.
- **Distribution.** Les classes ont la même largeur : borne gauche incluse, droite exclue sauf le maximum. Série constante : une classe. Les montants nuls au sens SQL, NaN et infinis sont exclus et décomptés. Les zéros numériques sont des observations.
- **Matrice.** Les axes suivent l’ordre de première apparition. En SQL, sans tri explicite, les couples sont d’abord ordonnés par x puis y : l’ordre de lecture d’une table n’est pas garanti. Pour un ordre métier, utilisez par exemple `d.sort("rank")`. Les doublons sont additionnés, ou moyennés avec `agg="mean"` ; une absence de mesure reste un tiret. Limite de 10 000 cellules, axes croisés compris.
- **Soldes et cibles.** La cascade suit l’ordre des lignes, exige des montants finis et ne rend pas les deux soldes sélectionnables. `start_label` et `end_label` nomment ces bornes. Le graphique `bullet` compare une valeur à une colonne ou une constante, sans écrêter les dépassements. Pour lier ces deux vues, x doit être unique.
- **Interruptions.** Un groupe sans aucune mesure reste absent sur une courbe, même après agrégation par `p.data` ou en SQL. Un zéro observé reste un zéro. Avec `cadence="day"`, les jours manquants sont détectés sur les dates originales, avant réduction.
- **Volumes.** Au-delà de 4 000 positions, les courbes conservent les bords des interruptions de chaque série et les extrêmes finis par intervalle. Si les ruptures seules épuisent le budget, Palier demande de réduire la plage au lieu de raccorder les segments. Un nuage échantillonné peut omettre un point rare. Pour mesurer une distribution, utilisez l’histogramme : il compte toutes les observations finies, pas seulement les bulles visibles.
- **Plotly.** `p.plotly(fig)` réserve la hauteur de `fig.layout.height` dès le montage. En son absence, `height=` sert de repli (360 px par défaut). L’export HTML inclut les figures et le moteur Plotly une seule fois ; pour une consultation entièrement hors ligne, évitez les ressources externes dans la figure elle-même.

### Ce qui remonte d’une source volumineuse

Avec `p.data(...)`, les filtres et les droits de lecture s’appliquent **avant** les calculs du graphique. Polars traite le plan local et l’entrepôt exécute le SQL. La limite SQL `max_rows` porte sur le résultat, pas sur le nombre de lignes lues dans l’entrepôt. Elle ne limite ni le coût ni les octets scannés.

| Vue | Résultat envoyé à Python |
|---|---|
| Matrice | Une ligne par couple observé, somme ou moyenne des valeurs finies. Une catégorie nulle affiche « — » et sélectionne bien les valeurs nulles. |
| Histogramme | Les effectifs et les bornes, en une requête. Au plus `bins` lignes ; les classes vides sont complétées à zéro. |
| Nuage | Au plus 4 000 points, ou `max_rows` si la limite SQL est plus basse. Le bandeau indique le nombre affiché et la population. Le tirage est sans remise, reproductible à moteur identique, indépendamment de l’ordre des lignes. L’unicité de la clé est contrôlée sur toute la population. |
| Cascade | Une ligne par mouvement, avec son cumul calculé à la source. Pour garantir l’ordre en SQL, utilisez `d.sort("rank")` avec une clé de tri sans ambiguïté. |
| Réalisé / cible | Une ligne par comparaison, uniquement les colonnes utiles. |

Une cascade ou une comparaison ne regroupe pas implicitement deux mouvements ou deux objectifs de même nom. Agrégez d’abord les écritures au niveau voulu, par exemple `d.group_by("product").agg(revenue="sum")`, puis utilisez une cible fixe ou une colonne au même niveau de détail. Une limite dépassée reste une erreur : aucun mouvement n’est tronqué en silence.

**Sur BigQuery**, la matrice ne numérote pas les lignes sources. Avec un tri explicite sur plusieurs colonnes, elle conserve le premier tuple de tri de chaque cellule, puis ordonne les cellules. L’histogramme groupe les observations par numéro de tranche entier. Pour le nuage, préférez `select="Identifiant"` si une clé unique est disponible : le tirage utilise directement cette clé. Sans clé, seules les observations de coordonnées, couleur et taille identiques sont numérotées ensemble afin que les répétitions conservent leur poids. Les nuages très répétitifs peuvent donc créer des partitions déséquilibrées. Le cumul de la cascade porte sur au plus `max_rows + 1` lignes, dont une sert à détecter le dépassement.

### Interactions et diffusion

Un survol ne filtre pas. Cliquez sur une marque, utilisez le sélecteur au clavier, ou passez par **Données**. Le lecteur d’une courbe permet de parcourir les points avant de confirmer. Une sélection ne modifie que les vues qui la lisent. Recliquer la marque la retire.

Un clic ou Entrée sur le nom d’une série la masque ou la rétablit ; **Maj + clic** l’isole, puis rétablit l’ensemble. La légende est locale au graphique. Une série masquée ne disparaît pas du jeu de données. Le bouton de téléchargement crée un **SVG** vectoriel ou un **PNG** à partir de la fenêtre et des séries visibles, sans le curseur. Les filtres liés appliqués et la sélection visible sont rappelés sous le titre de l’image.

L’HTML autonome conserve le survol, les légendes, le changement de thème et l’export d’image des graphiques natifs. Il fige les résultats Python : pas de recalcul croisé ni de commande serveur. En mode strict, une réduction signalée ou une table tronquée reste une alerte bloquante. Sans JavaScript, les matrices, histogrammes, cascades et comparaisons restent lisibles sous forme de tableaux formatés : montants, pourcentages, unités et bornes des classes.


## Vérification

```sh
python -m pytest -q tests/test_chart_gallery.py tests/test_chart_pushdown.py
cargo build --release --locked --manifest-path server/Cargo.toml
python -m tools.native.browser --cases charts --repeats 1 --report server/target/charts.json
```

Les tests de données mesurent notamment les lignes réellement rendues par DuckDB (150 000 entrées) et Polars (500 000 entrées), puis contrôlent les filtres au voisinage des bornes. PostgreSQL est testé sur un cluster local éphémère si disponible ; BigQuery utilise un pilote de test, sans projet distant.

Le dernier parcours nécessite Plotly, Playwright et ses navigateurs Chromium et WebKit. Il vérifie les sélections, le survol, le dégagement des libellés de cascade et la précision des montants sur ordinateur et mobile. Il lit les fichiers téléchargés et ouvre les instantanés avec et sans JavaScript. Ajoutez `--chart-captures server/target/captures` pour conserver les vues.

## Plotly

Avec l’option `plotly`, passez une figure ou un dictionnaire à `p.plotly`. La hauteur de la figure prime sur celle du composant. Un dictionnaire ne reçoit pas de modèle implicite. L’export HTML intègre le moteur Plotly si nécessaire, sans rendre locales les éventuelles ressources distantes référencées par votre figure.
