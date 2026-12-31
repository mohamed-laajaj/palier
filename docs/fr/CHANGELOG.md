# Notes de version

[English](../../CHANGELOG.md) · [Prise en main](README.md)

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
