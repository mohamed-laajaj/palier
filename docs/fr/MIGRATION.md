# Migrer vers Palier

[English](../MIGRATION.md) · [Accueil](README.md)

Palier monte un graphe réactif par session. Il ne fournit plus de moteur compatible Streamlit.

## De Palier 1.2 vers 1.3

Les versions minimales de Python et des dépendances restent inchangées. Vérifiez ces comportements avant la mise à jour :

1. **Isolation des sessions.** Plusieurs sessions peuvent partager un thread. Ne stockez pas les données d’un utilisateur dans `threading.local()` ni dans les variables globales des modules importés. Utilisez l’état de session. Réservez `@p.resource` aux valeurs indépendantes de l’utilisateur et utilisables en parallèle. Un appel bloquant peut retarder les autres sessions du même thread. Voir le [dimensionnement des workers](SIZING.md).
2. **Reconnexion.** Après 30 secondes de déconnexion, Palier peut libérer la vue d’une session inactive si sa dernière révision dispose d’un point de reprise complet. Le code de montage peut s’exécuter à nouveau à la restauration. Réservez les effets de bord aux commandes. Réglez `PALIER_DETACH_LIVE_S=0` pour désactiver l’hibernation. La session détachée expire toujours après `PALIER_SESSION_TTL_S` (600 secondes par défaut) et le point de reprise ne survit pas au redémarrage du serveur.
3. **Fichiers DuckDB.** Préférez des fichiers immuables et versionnés pour la [pagination directe](REMOTE_TABLES.md#duckdb). Après une réponse HTTP 410, actualisez la vue. Si le fichier peut changer et que le résultat doit rester stable, passez `snapshot=True` à `p.sql.duckdb`. Les autres projections, notamment avec un tri ou une limite explicites, peuvent encore nécessiter de l’espace disque temporaire. Les connexions en lecture seule restent ouvertes 15 secondes après usage. Pour remplacer un fichier immédiatement, surtout sous Windows, réglez `PALIER_DUCKDB_IDLE_S=0` et attendez la fermeture de tous les lecteurs.
4. **Égalité réactive.** Si chaque écriture doit notifier les observateurs, passez `equals=False` à `p.state` ou `p.derived`. Deux petits dictionnaires distincts peuvent désormais éviter une notification si leurs valeurs prises en charge sont égales et que les clés ont les mêmes types et le même ordre. La forme `p.derived(compute=...)` reste valide.
5. **Exploitation.** Vérifiez les [limites et quotas](OPERATIONS.md#limites-et-quotas). Si le cache manque de place pour une table locale, la vue peut afficher une erreur plutôt qu’un lien cassé. Surveillez `publication_failures` et `hibernation_blocked`. Si `lost_events` augmente, vérifiez les reçus de l’application avant de relancer une commande.

## De Palier 1.1 vers 1.2

Palier 1.2.0 conserve la compatibilité de l’API Python stable 1.x tout en resserrant plusieurs réglages par défaut et le filtrage de sécurité. Vérifiez ces points lors du passage de 1.1.0 à 1.2.0 :

1. **Surveillance de fichiers hors boucle locale** : `PALIER_WATCH` vaut désormais `false` par défaut sur une adresse non locale (toujours `true` sur la boucle locale). Définissez explicitement `PALIER_WATCH=1` si vous comptez sur le rechargement automatique hors localhost.
2. **Isolation de l’environnement des workers** : les secrets d’authentification du serveur (`PALIER_JWT_SECRET`, `PALIER_PROXY_SECRET`, `PALIER_METRICS_TOKEN`, `PALIER_JWKS_FILE`) ne sont plus transmis aux workers Python ni aux sessions isolées. Un avertissement est aussi journalisé au démarrage si un secret HS256 fait moins de 32 octets.
3. **Filtrage CSS et Markdown** : les feuilles de style personnalisées refusent désormais les règles `@import` et `url(...)` non sûres, et les liens/images Markdown ainsi que `p.image` rejettent les schémas dangereux (`javascript:`, `vbscript:`, `data:` non sûrs). Vérifiez vos thèmes personnalisés ou contenus Markdown si une règle est retirée.
4. **Instantanés PostgreSQL et quotas serveur** : le nombre de transactions d’instantané PostgreSQL simultanées par worker est borné par `PALIER_MAX_PG_SNAPSHOTS` (défaut `16`), et de nouveaux réglages facultatifs (`PALIER_MAX_SESSIONS_PER_IP`, `PALIER_MAX_TABLE_BYTES`, `PALIER_MAX_REMOTE_EXPORTS`, `PALIER_MAX_REMOTE_PAGES`, `PALIER_JWT_LEEWAY_S`) sont disponibles dans la [configuration d’exécution](CONFIGURATION.md).
5. **Téléchargements** : la neutralisation des formules CSV (`safe_formulas=True`) et le typage Excel natif (`excel_types="native"`) sont activables à la demande sur `p.download` ; les comportements par défaut restent rétrocompatibles.

## De Palier 1.0 vers 1.1

Palier 1.1.0 resserre les planchers de dépendances, l’usage des signaux, les exports stricts, la validation de configuration au démarrage et la reprise de session. Vérifiez ces points avant de passer de 1.0.x à 1.1.0 :

1. **Dépendances** : montez `pyarrow` à `>=26.0.1` (et `numpy` à `>=2.0` si NumPy est installé). Pour BigQuery, passez `google-cloud-bigquery` à `>=3.35` (`>=3.47` avec `bigquery-storage`). Voir [les versions minimales](DEPENDENCIES.md).
2. **Interpolation de signaux** : `str(signal)` et les chaînes formatées comme `f"{signal}"` lèvent désormais `ReactiveError`. Passez le signal directement à un composant de sortie, lisez `signal()` dans `@p.derived` ou `@p.view`, ou utilisez `repr(signal)` pour le diagnostic.
3. **Menus à choix multiple** : `p.select(..., multiple=True)` refuse désormais la valeur sentinelle `"all"` dans ses options. Utilisez `p.ALL` ou `empty="all"` pour le filtre ouvert.
4. **Commandes et panneaux suspendus** : une commande refuse un devis invalidé pendant que le panneau était masqué ou en attente. Attendez la valeur actualisée et vérifiez le reçu métier avant de relancer.
5. **Exports et HTML strict** : l’export refuse un chemin de sortie qui désigne le script source ainsi que les noms de colonnes ambigus ou dupliqués. `palier export html --strict` refuse aussi `p.component` sans texte `fallback=` et les liens ou images Markdown non résolus.
6. **Configuration au démarrage** : les booléens/nombres invalides ou le conflit entre `--run-timeout > 0` et `PALIER_ISOLATE_SESSIONS=0` arrêtent désormais le démarrage au lieu de retomber silencieusement sur la valeur par défaut. Voir [les notes de migration de configuration](CONFIGURATION.md#migration).
7. **Authentification et reprise navigateur** : un JWT arrivé à échéance ferme son WebSocket (`4401`) ; définissez `PALIER_JWT_REQUIRE_EXP=1` pour exiger `exp` aussi en HS256. La reprise navigateur vide les saisies non envoyées en cas de changement d’identité ou de secret court/éphémère. Les erreurs affichées au visiteur portent une référence `E-…` au lieu du message privé de l’exception ; voir [les erreurs applicatives](ERRORS.md).

## Depuis une version de développement

- Déclarez `locale = "fr"` dans `[ui]` de `palier.toml` pour conserver le français. `p.page(locale=...)` est prioritaire. `p.locale()` permet de traduire les libellés de votre application. Une charte peut imposer le format numérique indépendamment de la langue.
- Si votre ancien thème n’existe plus, utilisez `"contrast"` dans le TOML et le Python, ou `themes.CONTRAST`. Les CSS déjà enregistrés restent lisibles. Studio en crée un nouveau au lieu d’écraser le vôtre.
- Les exemples, leurs colonnes et leurs paramètres d’URL utilisent des noms anglais. Les préférences du tableau de factures utilisent désormais `billing.invoices`. Les données locales ne sont pas effacées. Le nouvel exemple `chat_history.py` crée une base à côté du script. Pour retrouver les anciennes conversations, pointez le stockage sur la base SQLite d’origine.
- `keep_alive=True` conserve les pages visitées et suspend les panneaux cachés. Sur `p.tabs`, il faut aussi `lazy=True`. Utilisez des clés distinctes. Par défaut, le démontage est inchangé.
- Un dictionnaire Plotly ne reçoit plus de modèle implicite. Déclarez le modèle si nécessaire. `layout.height` est prioritaire sur la hauteur du composant. Vérifiez le rendu dans l’application et dans l’export HTML.

## 1. Partir de votre code actuel

- **Application réactive du prototype** : remplacez les imports de `palier.v2` par `palier`. Supprimez la ligne `api = "Palier"` de `palier.toml`, pas vos sections `[sources]` et `[warehouses.*]`. Si le fichier est vide, retirez-le. Utilisez `palier run app.py`, sans `--profile` ni variable de sélection du moteur.
- **Application Streamlit ou premier prototype natif** : conservez l’original à part. Remplacer l’import ne traduit pas un script impératif. Les contrôles renvoient des signaux, les calculs suivent leurs lectures et les commandes ne se déclenchent qu’au clic. Commencez par un écran et comparez quelques parcours sur les mêmes données.
- **Outils** : l’éditeur visuel, le convertisseur de scripts, les diagnostics AST et les certificats des prototypes ne font pas partie de cette distribution. L’inspecteur décrit une exécution réelle, pas une preuve d’équivalence.

Lancez `palier init pilote` pour créer un devis, ou créez vous-même `app.py`. Pour les fichiers et les DataFrames, installez aussi l’option `data` décrite dans le [guide d’installation](README.md#installation).

## 2. Séparer la déclaration des calculs

Avant, dans un script Streamlit :

```python
import streamlit as st

n = st.slider("Quantité", 1, 100, 4)
prix = st.number_input("Prix", min_value=0, value=25)
st.metric("Montant", f"{n * prix} €")
if st.checkbox("Voir le calcul"):
    st.write(f"{n} × {prix}")
```

Après, dans le nouveau `app.py` :

```python
import palier as p
p.page(locale="fr")

n = p.slider("Quantité", 1, 100, 4, key="n")
prix = p.number("Prix", 25, min=0, key="prix")
montant = p.derived(lambda: n() * prix())
p.metric("Montant", montant, format="EUR")
details = p.toggle("Voir le calcul", key="details")

@p.view
def calcul():
    if details():
        p.text(p.derived(lambda: f"{n()} × {prix()}"))
```

Lancez `palier run --inspect app.py`. Le montant initial est 100,00 €. Avec une quantité de 7, il passe à 175,00 €. Cochez puis décochez « Voir le calcul » : seul le détail apparaît puis disparaît. Dans « Pourquoi ce calcul ? », sélectionnez le montant et cliquez sur son nœud : la quantité et le prix sont ses deux sources, pas la case à cocher.

### Les traductions utiles

| Habitude Streamlit | Écriture native | Ce qui change |
|---|---|---|
| `st.session_state["x"]` | `x = p.state(0)`, puis `bind=x` | Déclarer l’état au-dessus des branches qui le partagent. |
| `st.selectbox` / `st.multiselect` | `p.select(..., multiple=False / True)` | Le retour est une référence. Passer celle-ci à un composant ; lire `x()` dans une formule. |
| `st.columns(2)` | `with p.grid(2):` | Les enfants occupent la grille dans leur ordre de déclaration. |
| `st.tabs` | `a, b = p.tabs(["A", "B"])` | Utiliser `with a:` ; pour un montage à la demande, `lazy=True` et `@a` sur une fonction. |
| `if st.checkbox(...):` | Contrôle externe et `if afficher():` dans `@p.view` | Lire un contrôle créé par cette même vue pour reconstruire son propre parent est refusé. |
| Calcul local sur DataFrame | `@p.derived` | Lire les dépendances dans la formule et renvoyer une nouvelle valeur. Ne pas muter le tableau d’entrée. |
| `st.cache_data` sur une lecture distante | `@p.query(inputs=..., scope=..., ttl=...)` | Déclarer les paramètres, la durée et les droits de partage. Ce n’est pas un cache de fonctions synchrones arbitraires. |
| `if st.button(...):` | `@p.command` puis `p.button(..., command=...)` | L’écriture ne part que sur clic. Une commande peut invalider ses sources après succès. |
| `st.rerun()` après écriture | `invalidates=[source]` ou `source.refresh()` | Invalider la lecture concernée au lieu de recommencer le script. |
| `st.dataframe` et téléchargement | `t = p.table(d)` puis `p.download("Excel", data=t.filtered)` | Le curseur réutilise le tri et la recherche du tableau Rust. |

## 3. Migrer les données sans dupliquer les filtres

Dans [l’exemple d’exploration](../../examples/reactive/exploration.py), la région filtre les produits disponibles et les commandes. Avec le fichier [sales.csv](../../examples/reactive/sales.csv) à côté du script :

```python
import palier as p
p.page(locale="fr")

ventes = p.data("sales.csv")
region = p.select("Région", ventes.distinct("region"), key="region")
zone = ventes.where(region=region)
produit = p.select("Produit", zone.distinct("product"), key="product")
vue = zone.where(product=produit)
p.metric("CA", vue.sum("revenue"), format="EUR")
p.metric("Commandes", vue.count())
table = p.table(vue)
p.download("Exporter", data=table.filtered, format="xlsx")
```

Vérifiez **South / Stool → 900 € et 2 commandes**. Pour un filtre multiple, une sélection vide signifie « tout » par défaut. Utilisez `empty="none"` pour demander zéro ligne. La liste Python `[]` n’autorise jamais une ligne. Pour une barre liée, utilisez `barres = p.bar(zone, x="product", y="revenue", select="product")` puis `zone.where(product=barres.selection)`.

Pour un rapport HTML hors ligne, remplacez `remote=True` ou `remote="auto"` par une projection ordinaire bornée, par exemple `p.table(vue.limit(5000))`. Retirez les options de pagination automatique. `--max-table-rows` limite la copie intégrée au HTML, pas la requête SQL.

Pour passer à SQL, remplacez la source par un nom déclaré dans `[warehouses.ventes]` et conservez les noms de colonnes. Les opérations prises en charge s’exécutent dans l’entrepôt. Les menus SQL arrivent de façon asynchrone, triés avec les valeurs nulles en dernier. Ne dépendez pas de l’ordre de lecture d’un fichier pour choisir une valeur initiale. Un export ordinaire ne couvre que la projection reçue. Pour figer toute la vue SQL sur disque et la parcourir par pages, voir [le mode distant](REMOTE_TABLES.md). Voir [les limites et les politiques SQL](REACTIVITY.txt).

## 4. Distinguer une lecture d’une mutation

Dans [l’exemple de réservation](../../examples/reactive/reservations.py), la disponibilité est une requête et la réservation une commande. Les arguments du bouton appartiennent à la révision affichée. Un clic obsolète est refusé, mais deux sessions peuvent encore vouloir la même place : utilisez une contrainte d’unicité et une transaction côté base, ainsi que `ctx.intent_id` pour rendre une nouvelle tentative idempotente.

Les paramètres d’une requête passent par `inputs=`. Le code asynchrone ne lit pas directement les signaux. Par défaut, le cache est privé. Utilisez `scope="user"` pour des résultats propres à une identité authentifiée et `scope="global"` uniquement pour des résultats publics. Ne forcez pas la même `cache_key` sur des clients qui consultent des tenants, environnements ou périmètres différents.

## 5. Comparer les résultats et basculer

1. Rejouez vos parcours dans les deux applications, avec les mêmes données et des sessions indépendantes. Testez aussi la liste d’autorisations vide et un changement de filtre pendant une requête.
2. Sur le devis, essayez `palier export html app.py --param n=7 --param details=true --strict -o devis.html`. Ouvrez le fichier hors connexion. Il doit contenir 175,00 € et le détail. Les contrôles et les commandes ne rejouent pas Python.
3. Vérifiez le graphe et les compteurs SQL avec `--inspect`, pas avec les diagnostics AST des anciens profils. La référence de l’API installée est disponible via `palier docs --llm` ou `palier docs --json`.
4. Ne basculez que les écrans dont les dépendances ont une traduction satisfaisante. Palier n’est pas un remplacement automatique de `st.data_editor`, des composants Streamlit tiers ni de `--edit`. Les autres applications peuvent rester dans leurs dossiers actuels.
