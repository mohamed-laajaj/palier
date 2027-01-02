# Guides Palier

[English](../README.md) · [Accueil (FR)](README.md) · [Historique](CHANGELOG.md)

Choisissez le guide correspondant à votre besoin du moment.

## 1. Démarrer et comprendre le modèle

- [Venir de Streamlit ou Shiny for Python](FROM_STREAMLIT_SHINY.md) — correspondances rapides et recettes pour passer des reruns complets au graphe réactif Palier.
- [Gabarits exécutables et extras Plotly](EXAMPLES.md) — profils d’installation minimaux, `palier init`, passage de `sales` à votre CSV et prérequis Plotly / Express.
- [Guide du moteur réactif](REACTIVITY.txt) — signaux, `@p.derived`, `@p.view`, `p.query`, `p.stream`, `p.command` et plans de données.
- [Erreurs applicatives](ERRORS.md) — diagnostiquer une erreur, tracer les recalculs avec `--inspect` et éviter les pièges courants.

## 2. Construire une application de données

- [Graphiques](CHARTS.md) — huit graphiques natifs, sélections liées et figures Plotly.
- [Grandes tables SQL](REMOTE_TABLES.md) — pagination sur DuckDB, PostgreSQL et BigQuery.
- [Exports et rapports](REPORTS.md) — rapports HTML stricts, protection des formules CSV et types de cellules XLSX.
- [Thèmes et Palier Studio](STUDIO.md) — thèmes intégrés, CSS local et éditeur visuel hors ligne ou connecté.
- [Modules applicatifs réutilisables](MODULES.md) — structurer une application sur plusieurs fichiers.
- [Interfaces de chat](CHAT.md) et [Architecture du chat](CHAT_ARCHITECTURE.md) — gestionnaires dédiés, confirmations et historique durable.

## 3. Déployer et exploiter

- [Configuration d’exécution](CONFIGURATION.md) — `palier.toml` (`[ui]`, `[sources]`, `[warehouses]`), langue et présentation.
- [Conteneur et notices](DEPLOYMENT.md) — image Docker, sondes de santé et licences tierces.
- [Exploitation](OPERATIONS.md) — workers, affinité de session, authentification, quotas, retour arrière et `/metrics`.
- [Dimensionnement et performance](SIZING.md) — pool d’acteurs, hibernation de session et budgets mémoire.
- [Limites de confiance](THREAT_MODEL.md) — frontières d’exécution et hypothèses de sécurité.

## 4. Contrats et maintenance

- [Compatibilité 1.x et versions](COMPATIBILITY.md) — niveaux Stable, Provisoire et Interne, et contrôle avant mise à jour.
- [Dépendances prises en charge](DEPENDENCIES.md) — base minimale (`pyarrow` seul) et profils plancher/courant testés.
- [Notes de migration](MIGRATION.md) — évolutions nécessitant une action lors d’une mise à jour.
- [Inventaire des assertions debug-only](DEBUG_ONLY_CHECKS.md) — invariants audités du moteur.

*Rythme de synchronisation :* les guides de niveau 1 (`README`, index des guides, `EXAMPLES`, `COMPATIBILITY`, `CHANGELOG`) sont maintenus synchronisés EN/FR dans chaque PR. Les guides de référence de niveau 2 sont mis à jour en anglais au fil de l’eau puis resynchronisés en français en lot avant publication.
