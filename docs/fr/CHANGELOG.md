# Notes de version

[English](../../CHANGELOG.md) · [Prise en main](README.md)

## Unreleased

- Enrichissement de `palier run --inspect` pour les data analysts : affichage des noms de fonctions Python et de `fichier:ligne` (nom de fichier seul, O(1)), requêtes SQL paramétrées (sans valeurs liées), octets facturés BigQuery par requête, raison du repli Parquet sur DuckDB et alertes lorsque des filtres `where()` sont dupliqués au lieu d’être partagés.
- Ajout de la commande `palier demo` (Provisoire) pour lancer une démonstration interactive prête à l’emploi depuis la roue de base (`pyarrow` seul, sans cloner le dépôt) et du [guide de transition depuis Streamlit et Shiny](FROM_STREAMLIT_SHINY.md).
- Ajout de l’option `columns=` sur `p.table` (Provisoire) : configuration par colonne de `label`, `format` (`euro`, `dollar`, `percent`, `compact`, `plain`, `distance`, formats printf/date), `help`, `display_text` et `type` (`progress`, `checkbox`, `link`, `image`, `line_chart`, `area_chart`, `bar_chart`) sur tables locales, tables SQL distantes et en-têtes d’export HTML, avec filtrage strict des URL (`http:`/`https:`).
- Réexport de `p.QueryUnavailable` dans `palier.__all__` pour gérer les lectures `@p.query` indisponibles sans importer de module interne.
- Correction de l’ordre de la file d’événements navigateur (`Views.send()`) : les clics `p.button(..., queue=True)` en attente restent strictement en ordre FIFO devant les filtres saisis ensuite, sont annulés proprement avec notification si la cible liée change avant envoi (`A -> B -> A`), et ne sont jamais rejoués après déconnexion.
- Ajout d’une info-bulle explicative (`disabled_reason`) sur les boutons de commande en attente d’entrées ou de données à jour.

## 1.3.0 — 1er janvier 2027

- Chaque worker partagé utilise désormais un nombre borné de threads au lieu d’en créer un par session. Chaque session reste sur le même thread et conserve son propre contexte Python. Avec `@p.resource`, les sessions d’un même worker peuvent partager une valeur qui supporte les accès concurrents.
- Après 30 secondes de déconnexion, Palier peut libérer le moteur Python et la vue Rust d’une session inactive si son point de reprise est complet et à jour. Les reconnexions simultanées partagent une seule restauration, sans rejouer les commandes. Voir le [guide de dimensionnement](SIZING.md).
- Les tables distantes DuckDB éligibles se lisent directement dans le fichier, sans copie Parquet privée. Un changement détecté du fichier invalide la référence (HTTP 410). Utilisez `snapshot=True` pour figer un résultat. Les connexions en lecture seule sont réutilisées par fichier.
- Ajout de `equals=` à `p.state` et `p.derived`. Deux petits dictionnaires égaux peuvent éviter des recalculs sans masquer les changements d’ordre ou de type des clés. La CLI diffère le chargement de PyArrow. Les histogrammes utilisent les opérations vectorisées d’Arrow lorsqu’elles préservent les effectifs par classe.
- Le serveur vérifie la disponibilité des tables et des fichiers avant de publier une vue. Les exports XLSX directs de DuckDB contrôlent les horodatages de toutes les lignes filtrées avant l’envoi des en-têtes. De nouvelles métriques signalent les obstacles à l’hibernation, les échecs de publication et les événements dont l’issue reste incertaine. Voir les [notes de migration](MIGRATION.md#de-palier-12-vers-13).

## 1.2.0 — 1er janvier 2027

- Ajout de `p.code`, `p.progress`, `p.image`, `p.expander` et `p.input(..., secret=True)` pour les champs masqués (jamais enregistrés dans le stockage navigateur ni dans l’URL).
- Extension de `p.download` aux contenus bruts (`bytes`, `str`, appelables ou signaux) avec `filename=` et `mime=`, neutralisation facultative des formules CSV (`safe_formulas=True`) et types Excel natifs (`excel_types="native"`).
- Durcissement du serveur Rust : compression DEFLATE des exports XLSX en flux, délai de lecture des en-têtes HTTP de 15 s, exemption de `/health` et `/ready` vis-à-vis de la limite de connexions, et quotas d’exploitation `PALIER_MAX_SESSIONS_PER_IP`, `PALIER_MAX_TABLE_BYTES`, `PALIER_MAX_REMOTE_EXPORTS`, `PALIER_MAX_REMOTE_PAGES`, `PALIER_JWT_LEEWAY_S` et `PALIER_MAX_PG_SNAPSHOTS`.
- Retrait des secrets d’authentification (`PALIER_JWT_SECRET`, `PALIER_PROXY_SECRET`, `PALIER_METRICS_TOKEN`, `PALIER_JWKS_FILE`) de l’environnement des workers Python et des sessions isolées, avertissement au démarrage si un secret HS256 fait moins de 32 octets, `PALIER_WATCH` désactivé par défaut hors boucle locale, et filtrage renforcé des CSS personnalisés et des URI Markdown/images en direct comme à l’export HTML.
- Passage du moteur réactif à une évaluation itérative (sans limite de récursion Python sur les chaînes profondes), corrections de cas limites Arrow/Dataset, reprise sur arrêt de worker, mise en page mobile et accessibilité (`prefers-reduced-motion`, repères `<header>`/`<main>`, anneaux de focus).
- Ajout des roues binaires officielles Linux ARM64 (`manylinux_2_28_aarch64`), adoption de la politique de stabilité 1.x dans la [compatibilité](COMPATIBILITY.md) et contrôle systématique `ruff`, `mypy`, `cargo fmt`, `cargo clippy` et notices tierces en CI. Voir les [notes de migration](MIGRATION.md#de-palier-11-vers-12).

## 1.1.0 — 31 décembre 2026

- Une commande n’utilise plus un devis invalidé pendant que son panneau était masqué. Si la lecture est en attente ou périmée, l’action peut être refusée. Attendez la valeur actualisée et vérifiez le reçu avant de recommencer.
- L’export refuse les chemins qui désignent la source et les noms de colonnes ambigus. Le HTML strict refuse aussi un composant sans repli ou une destination Markdown perdue. Pour un rapport hors ligne, donnez un texte `fallback=` à `p.component`.
- La reprise vérifie l’identité avant de rétablir les saisies. En cas de changement de compte ou de continuité incertaine, la session repart à vide. Un JWT qui expire ferme sa connexion à échéance. Utilisez `PALIER_JWT_REQUIRE_EXP=1` pour imposer une échéance en HS256.
- Le visiteur reçoit une référence d’incident au lieu des détails privés de l’exception. Utilisez l’inspection locale pour le diagnostic. Après un arrêt forcé, vérifiez les reçus métier : les écritures en vol ne sont pas rejouées.
- Les signaux refusent l’interpolation accidentelle dans une chaîne. Lisez le signal dans une vue ou un calcul dérivé ; passez explicitement les entrées des commandes. Le paquet inclut `py.typed`. Vérifiez la [compatibilité](COMPATIBILITY.md) et les [versions minimales](DEPENDENCIES.md), dont PyArrow 26.0.1, avant la mise à jour.
- La provenance `TIMESTAMP_NS` de DuckDB est conservée après `.limit()` et à l’export XLSX. Les scalaires numériques finis NumPy et Pandas sont normalisés dans les contrôles, graphiques et métriques, et les grands entiers formatés en EUR conservent une précision décimale exacte.
- Les curseurs dynamiques conservent le focus lors des changements de bornes, les menus à choix multiple améliorent le nommage accessible et la touche `Escape`, et la recherche Rust gère la casse Unicode et les valeurs typées. `palier run` nettoie les dossiers temporaires d’envoi après un arrêt brutal, chaque montage d’application s’isole dans son module, et `dev` comme le profil minimal incluent `hatchling`.
- Libellés des graphiques, navigation au clavier, écrans étroits et lecture des rapports ont été revus. Les contrôles portent aussi sur les roues, les notices natives, l’usage hors ligne et le retour arrière. Voir les [notes de migration](MIGRATION.md#de-palier-10-vers-11) et le [guide d’exploitation](OPERATIONS.md).

## 1.0.1 — 31 décembre 2026

- Installez Palier depuis PyPI avec `python -m pip install palier`. La version comprend des paquets binaires pour macOS, Windows et Linux ainsi qu’une archive des sources.
- L’archive des sources et les paquets binaires incluent le texte intégral de la licence Apache 2.0.

## 1.0.0 — 31 décembre 2026

Première version publique de Palier, un framework Python réactif pour les applications de données.

- Construisez vos vues avec des signaux, des valeurs dérivées et des commandes. `keep_alive=True` conserve les pages et les onglets paresseux déjà visités en suspendant les vues masquées.
- Explorez les données Arrow, Polars et SQL avec des filtres, graphiques et tableaux liés. Exportez les lignes filtrées en CSV ou XLSX.
- Utilisez huit types de graphiques natifs ou Plotly, y compris dans les exports HTML autonomes.
- Ajoutez un chat avec réponses en continu, blocs interactifs, confirmations d’actions et historique facultatif.
- Personnalisez la présentation avec Palier Studio. L’anglais est la langue par défaut ; le français se configure par projet ou par page.

Consultez le [guide de migration](MIGRATION.md) pour les projets issus de prototypes.
