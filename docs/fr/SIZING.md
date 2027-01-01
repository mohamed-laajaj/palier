# Guide de dimensionnement et de performance en production

[English](../SIZING.md) · [Exploitation](OPERATIONS.md) · [Configuration](CONFIGURATION.md) · [Compatibilité](COMPATIBILITY.md)

Ce guide explique comment Palier consomme le CPU, la mémoire, les threads et le disque sous charge multi-utilisateurs, ainsi que les bons schémas d’écriture pour éviter les pièges classiques en production.

## 1. Modèle de processus et de threads

Palier exécute un binaire serveur Rust (`palier-server`) qui supervise `PALIER_WORKERS` (`--workers`) processus workers Python :

- **Plan de données Rust** : gère les entrées/sorties HTTP/WebSocket, l’authentification, la déduplication CAS des tables Arrow (`table_cas`), la pagination virtuelle, le tri, le filtrage et les exports CSV/XLSX en flux compressés DEFLATE.
- **Workers Python** : chaque worker s’appuie sur un **pool d’acteurs partitionné (sharded)** d’au plus `PALIER_RUNNER_THREADS` threads OS réutilisés (défaut `min(16, max(4, nb_cœurs))`). Chaque session reste épinglée sur un même thread durant toute sa vie : ordre FIFO strict par session, compatibilité garantie avec les objets affines au thread (`sqlite3`, `contextvars`), et nombre d’arènes `mimalloc`/`jemalloc` strictement borné même avec des centaines de sessions simultanées.
- **Oversubscription Polars / Rayon** : lorsque `--workers > 1` et que `POLARS_MAX_THREADS` n’est pas défini, Palier borne automatiquement `POLARS_MAX_THREADS` à `max(2, nb_cœurs // workers)`. En conteneur (par ex. pod Kubernetes limité à 4 vCPU sur un hôte 64 cœurs), définissez explicitement `POLARS_MAX_THREADS` selon le quota CPU du pod.

### Dimensionnement conseillé des workers

| Profil de charge | `--workers` | `PALIER_RUNNER_THREADS` | `POLARS_MAX_THREADS` | Remarques |
|---|---|---|---|---|
| 1–15 utilisateurs, graphiques / SQL légers | `1` | défaut (`4..8`) | non défini ou vCPU pod | Empreinte RAM minimale |
| 15–60 utilisateurs, tableaux de bord Polars / Arrow | `2..4` | `4..8` | `max(2, vCPU // workers)` | Contourne proprement le GIL Python |
| Scripts synchrones lents ou non fiables (`--run-timeout > 0`) | `1..2` | `1` (auto) | `2` | Un interpréteur enfant isolé par session (~100–130 Mio/session) |

## 2. Cycle de vie des sessions détachées à deux étages

Les onglets navigateur se déconnectent fréquemment (mise en veille, réseau mobile, changement de page). Garder les arbres Python et les tables Arrow en mémoire pendant 10 minutes fait monter la RAM en endurance, mais tout détruire au bout de 30 secondes fait perdre les filtres en cours.

Palier sépare la rétention détachée en deux étages :

1. **Grâce live courte (`PALIER_DETACH_LIVE_S`, défaut `30` s)** : conserve la session Python vivante et l’écran Rust pour une reconnexion instantanée sur F5 ou micro-coupure Wi-Fi.
2. **Hibernation sur checkpoint (`PALIER_DETACH_LIVE_S` .. `PALIER_SESSION_TTL_S`, défaut `30 s .. 600 s`)** : ferme la session côté worker Python et libère immédiatement les tables/assets Rust (sauf si une `@p.command` avec `intent_id` actif tourne encore), en ne conservant côté Rust que le checkpoint JSON borné à 64 Kio. Si l’utilisateur revient avant `PALIER_SESSION_TTL_S`, la session est restaurée de façon transparente sur le worker le moins chargé.

Définissez `PALIER_DETACH_LIVE_S=0` pour désactiver l’hibernation. Surveillez `palier_hibernated_sessions`, `palier_restored_sessions_total` et `palier_table_cas_bytes` sur `/metrics`.

## 3. Partager des données en lecture seule entre sessions

Palier exécute `app.py` dans un `AppModule` isolé par session afin qu’aucun état utilisateur ne fuite entre visiteurs. En contrepartie, appeler `pl.read_parquet(...)` ou `pd.read_csv(...)` en haut du script recharge et duplique le DataFrame pour chaque session.

Utilisez l’un des deux schémas sans duplication :

- **Fichiers Parquet / CSV** : passez directement le chemin à `p.data("sales.parquet")`, qui partage les buffers Parquet côté worker et le CAS Arrow côté Rust.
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

`@p.resource` s’initialise au plus une fois par worker sous verrou single-flight (zéro effet de meute au démarrage), interdit la lecture de signaux de session dans la fabrique (aucune fuite inter-utilisateurs) et accepte un rappel optionnel `close=` appelé au rechargement à chaud et à l’arrêt du worker. En mode `palier run --inspect`, Palier avertit sur `stderr` lorsqu’une variable globale du script alloue plus de 16 Mio par session hors `p.data()` ou `@p.resource`.

## 4. Séparation des feuilles `@p.query` et égalité réactive

- **Garder les feuilles `@p.query` indépendantes** : une requête `@p.query` en attente ne suspend que le `@p.derived` ou `@p.view` qui la lit (`_Pending`). Évitez de regrouper plusieurs requêtes lentes indépendantes dans un seul `@p.derived` partagé : une source lente bloquerait sinon des KPI voisins rapides.
- **Couper les recalculs sur les dictionnaires et objets métier** : `p.derived` et `p.state` court-circuitent automatiquement les recalculs en aval sur des `dict` distincts de même contenu scalaire (tout en conservant la notification en cas de mutation en place `d["k"] = v; s.set(d)`). Pour des objets personnalisés ou des horodatages bruyants, passez `equals=` explicitement (ex. `@p.derived(equals=lambda a, b: a.version == b.version)` ou `equals=False` pour toujours notifier).

## 5. DuckDB et grandes tables SQL

- **Pool de curseurs en lecture seule (`PALIER_DUCKDB_IDLE_S`, défaut `15` s)** : les sources `p.sql.duckdb(...)` sur fichier réutilisent une connexion maître `read_only=True` par chemin et créent un `.cursor()` léger par requête concurrente, supprimant le coût de réouverture du catalogue. Après `PALIER_DUCKDB_IDLE_S` secondes sans curseur actif (ou sur `.refresh()`), la connexion maître se ferme automatiquement afin que les pipelines ETL/dbt externes puissent prendre le verrou d’écriture sans `IOException`. Définissez `PALIER_DUCKDB_IDLE_S=0` pour fermer après chaque requête.
- **Tables distantes sans spooling** : `p.table(p.sql.duckdb("orders", database="orders.duckdb"), remote=True, row_key="id")` pagine, trie, filtre et exporte en flux directement via des curseurs DuckDB, avec **zéro fichier Parquet temporaire sur disque**. Les requêtes SQL arbitraires `p.sql.query(...)` et les bases `:memory:` conservent un instantané Parquet afin d’éviter de rejouer des jointures coûteuses à chaque défilement.
- **Borner les vues analytiques** : utilisez `remote=True` / `remote="auto"` ou `.limit(...)` sur les tables de plusieurs millions de lignes, et définissez `PALIER_MAX_TABLE_BYTES` pour borner la mémoire locale Rust.

## 6. Benchmarks reproductibles et garde-fous CI

Les mesures temps mur sur runners CI mutualisés présentent 5 à 20 % de bruit. Palier sépare donc la vérification continue en deux couches :

1. **Invariants déterministes en CI** (`tests/test_perf_invariants.py`) : exécutés sur chaque PR sans bruit temporel — import CLI sans `pyarrow`, exactitude bit-à-bit de l’histogramme vectorisé face à l’oracle `bisect`, nombre de threads OS borné sur 30 sessions, hibernation 2 étages libérant `table_cas_bytes == 0` avec reprise complète du checkpoint, libération automatique du verrou DuckDB et pagination/export sans spool, single-flight `@p.resource` et hachage zéro-copie `fast_table_ref`.
2. **Suite de benchmarks temps mur reproductible** (`python -m tools.native.bench_suite`) : exécutable sur machine dédiée avant chaque version pour suivre l’import CLI, l’histogramme Arrow 500k, les 10 requêtes DuckDB 500k et la latence/threads sur 30 sessions.
