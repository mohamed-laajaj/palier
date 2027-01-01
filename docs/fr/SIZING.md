# Guide de dimensionnement et de performance en production

[English](../SIZING.md) · [Exploitation](OPERATIONS.md) · [Configuration](CONFIGURATION.md) · [Compatibilité](COMPATIBILITY.md)

Choisissez une configuration de départ, puis testez-la sur une charge représentative, y compris les sessions inactives et les gros téléchargements.

## 1. Modèle de processus et de threads

Palier exécute un binaire serveur Rust (`palier-server`) qui supervise `PALIER_WORKERS` (`--workers`) processus workers Python :

- **Rust** gère l’authentification, les routes de session, HTTP/WebSocket, les droits sur les tables publiées, la déduplication Arrow et les exports locaux CSV et XLSX. DEFLATE concerne le XLSX.
- **Python** affecte chaque session à un thread fixe, avec son propre `contextvars.Context`. `PALIER_RUNNER_THREADS` vaut par défaut `min(16, max(4, cpu_count))` par worker partagé. Le planificateur cède la main après quatre messages ou 8 ms, entre deux messages. Un appel bloquant peut toujours retarder ses voisins. Ce plafond exclut bibliothèques natives et tâches de fond.
- **Oversubscription Polars / Rayon** : lorsque `--workers > 1` et que `POLARS_MAX_THREADS` n’est pas défini, Palier borne automatiquement `POLARS_MAX_THREADS` à `max(2, nb_cœurs // workers)`. En conteneur (par ex. pod Kubernetes limité à 4 vCPU sur un hôte 64 cœurs), définissez explicitement `POLARS_MAX_THREADS` selon le quota CPU du pod.

### Points de départ, sans garantie de capacité

| Profil de charge | `--workers` | `PALIER_RUNNER_THREADS` | `POLARS_MAX_THREADS` | Remarques |
|---|---|---|---|---|
| Graphiques / SQL légers | `1` | auto | non défini ou vCPU du pod | Mesurer le socle |
| Essai de tableaux de bord en parallèle | `2` | `4..8` | selon le quota CPU | Comparer attente et RSS |
| Scripts synchrones lents (`--run-timeout > 0`) | `1..2` | isolé | selon le quota CPU | Un interpréteur par session, pas un bac à sable |

## 2. Cycle de vie des sessions détachées à deux étages

Les onglets navigateur se déconnectent fréquemment (mise en veille, réseau mobile, changement de page). Garder les arbres Python et les tables Arrow en mémoire pendant 10 minutes fait monter la RAM en endurance, mais tout détruire au bout de 30 secondes fait perdre les filtres en cours.

Palier sépare la rétention détachée en deux étages :

1. **Grâce live courte (`PALIER_DETACH_LIVE_S`, défaut `30` s)** : conserve la session Python vivante et l’écran Rust pour une reconnexion instantanée sur F5 ou micro-coupure Wi-Fi.
2. **Hibernation conditionnelle** : après la grâce, Rust libère route et vue uniquement sur preuve d’un point de reprise JSON complet (≤64 Kio) de la dernière révision validée, sans rendu, tâche, chat, téléversement, lecteur distant ou événement en attente. Sinon, la session reste chaude jusqu’à expiration ou éviction sous pression. Les reconnexions partagent une reprise, sans rejouer les commandes. `PALIER_SESSION_TTL_S` (600 s) reste une échéance ferme après détachement, pas un stockage durable.

Définissez `PALIER_DETACH_LIVE_S=0` pour désactiver l’hibernation. Surveillez `palier_hibernated_sessions`, `palier_restored_sessions_total` et `palier_table_cas_bytes` sur `/metrics`.

## 3. Partager des données en lecture seule entre sessions

Chaque session exécute `app.py` dans un `AppModule` distinct. Les modules importés, les variables globales partagées et les données locales au thread ne sont pas privés. Une lecture CSV au premier niveau peut allouer un tableau par session.

Pour réduire les duplications :

- **Parquet** : passez le chemin à `p.data("sales.parquet")`. Rust déduplique les tables Arrow locales identiques après le premier envoi de chaque écran. L’accès reste lié à la vue publiée.
- **DataFrames préparés, modèles ML ou clients thread-safe** : enveloppez l’initialisation avec `@p.resource` :

```python
from pathlib import Path

import polars as pl
import palier as p

@p.resource
def load_sales():
    return pl.read_csv(Path(__file__).with_name("sales.csv"))

sales = p.data(load_sales())
p.table(sales)
```

`@p.resource` initialise une valeur synchrone par clé et génération dans un worker. Une initialisation en échec peut être retentée. Appelez la fabrique au montage, sans capturer d’utilisateur, de secret ni de donnée de session. La valeur doit supporter les accès concurrents. Un effacement ou rechargement retire la génération immédiatement ; `close=` s’exécute après la fermeture du dernier écran emprunteur et la fin de ses tâches. Une référence hors écran ne prolonge pas sa durée de vie.

## 4. Séparation des feuilles `@p.query` et égalité réactive

- **Garder les feuilles `@p.query` indépendantes** : une requête `@p.query` en attente ne suspend que le `@p.derived` ou `@p.view` qui la lit (`_Pending`). Évitez de regrouper plusieurs requêtes lentes indépendantes dans un seul `@p.derived` partagé : une source lente bloquerait sinon des KPI voisins rapides.
- **Égalité** : deux petits dictionnaires distincts de mêmes valeurs prises en charge, types de clés et ordre peuvent arrêter la propagation. Réécrire le même dictionnaire notifie. Utilisez `equals=False` pour toujours notifier, ou un comparateur couvrant tout changement observable.

## 5. DuckDB et grandes tables SQL

- **Pool en lecture seule** : `PALIER_DUCKDB_MAX_PATHS` (16) borne les chemins ouverts par processus. Les chemins inactifs sont retirés en premier. Si tous sont utilisés, un nouveau chemin est refusé. `PALIER_DUCKDB_IDLE_S` (15 s, 0 pour fermer au dernier usage) et `.refresh()` ne ferment pas un curseur en cours de requête.
- **Direct si éligible** : `p.table(p.data(p.sql.duckdb("orders", database="orders-v42.duckdb")), remote=True, row_key="id")`. Utilisez un fichier immuable versionné à clés strictement croissantes. Les autres cas peuvent nécessiter un [instantané privé](REMOTE_TABLES.md#duckdb).
- **Arrow** : `PALIER_MAX_TABLE_BYTES` limite l’admission des tables locales dans le cache Rust. `PALIER_IPC_BUDGET_BYTES` vaut 64 Mio par processus Python pour les encodages simultanés ≥4 Mio (octets logiques). Un encodage plus gros passe seul ; ce n’est pas un plafond de RSS.

## 6. Benchmarks reproductibles et garde-fous CI

Mesurez le socle Rust, chaque worker chaud, les tables uniques, le coût marginal des sessions chaudes et dormantes, les exports en vol et la marge. Relevez RSS et disque temporaire en régime stable puis au repos. Ni les octets de reprise ni `table_cas_bytes` ne mesurent la mémoire totale.

1. **Contrats de régression** : `tests/test_runtime_contracts.py` et `tests/test_perf_invariants.py` vérifient isolation, admission, lectures HTTP, libération, calculs et reprise. La sonde de threads compte les threads Python, pas tous les threads OS.
2. **Suite de benchmarks temps mur reproductible** (`python -m tools.native.bench_suite`) : exécutable sur machine dédiée avant chaque version pour suivre l’import CLI, l’histogramme Arrow 500k, les 10 requêtes DuckDB 500k et la latence/threads sur 30 sessions.

Lancez `python -m tools.native.load --workers 2 --sessions 2 12 --waves 2 --repeats 6 --report load.json`. Chaque vague vérifie les pages HTTP hors du chronométrage WebSocket, puis la libération. `queue_wait_max_us` et `run_max_us` sont des maxima depuis le démarrage, pas des centiles. Examinez `publication_failures` et `lost_events` ; rapprochez toute issue inconnue des reçus d’idempotence de l’application avant de réessayer.
