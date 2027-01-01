# Configuration d’exécution

[English](../CONFIGURATION.md) · [Exécution et limites de confiance](THREAT_MODEL.md)

Palier valide ses réglages d’exécution dès le démarrage dans la CLI (`palier run`), le serveur Rust (`palier-server`) et le worker Python (`palier.worker`). Les valeurs booléennes ou numériques invalides provoquent un refus immédiat au lieu d’un repli silencieux.

## Règles de lecture

- **Booléens** (insensibles à la casse après suppression des espaces) :
  - Vrai : `1`, `true`, `yes`, `on`
  - Faux : `0`, `false`, `no`, `off`
  - Absent ou vide / espaces seuls : applique la valeur par défaut du paramètre.
  - Toute autre chaîne (par exemple `enabled`, `disabled` ou `2`) bloque le démarrage avec un message citant le nom de la variable.
- **Entiers et nombres** :
  - Absent ou vide / espaces seuls : applique la valeur par défaut.
  - Texte non entier, flottant (pour un paramètre entier) ou valeur hors bornes : refus au démarrage.
- **Priorité de la CLI** : les options explicites de `palier run` (`--workers`, `--run-timeout`, `--isolate-sessions`, `--cancel-grace-ms`, `--inspect`) prennent le pas sur les variables d’environnement correspondantes.
- **Variables `PALIER_*` inconnues** : Palier émet un avertissement sur `stderr` citant **uniquement les noms** (jamais les valeurs) sans bloquer le démarrage. Les variables privées d’une application (comme une cible `dsn_env`) restent donc autorisées. Les valeurs sensibles (`PALIER_JWT_SECRET`, `PALIER_PROXY_SECRET`, `PALIER_METRICS_TOKEN`, ou toute variable inconnue) ne sont jamais journalisées.
- **Avertissements de modes permissifs** : Palier journalise au démarrage un avertissement explicite sur `stderr` (sans aucun secret ni jeton) lorsque `PALIER_AUTH_MODE=none` écoute hors boucle locale (y compris avec la commande par défaut du `Dockerfile` sur `0.0.0.0`), lorsque `PALIER_AUTH_MODE=jwt` utilise HS256 (`PALIER_JWT_SECRET`) sans `PALIER_JWT_REQUIRE_EXP=1`, ou si un secret HS256 fait moins de 32 octets. Les secrets d’authentification (`PALIER_JWT_SECRET`, `PALIER_PROXY_SECRET`, `PALIER_METRICS_TOKEN`, `PALIER_JWKS_FILE`) sont retirés de l’environnement des workers Python et des sessions isolées.

## Politique de délai d’exécution et d’isolation

Un délai positif `--run-timeout` / `PALIER_RUN_TIMEOUT_S` exige l’isolation par session afin qu’un appel synchrone bloqué puisse être arrêté de force à l’issue du délai de grâce.

| `--run-timeout` / `PALIER_RUN_TIMEOUT_S` | `PALIER_ISOLATE_SESSIONS` (env) | `--isolate-sessions` (CLI) | Résultat au démarrage et mode effectif |
|---|---|---|---|
| absent ou `0` | absent / vide / `0` | absent | Démarre en mode **partagé** |
| absent ou `0` | `1` / `true` | absent | Démarre en mode **isolé** |
| absent ou `0` | toute valeur valide | présent | Démarre en mode **isolé** |
| `> 0` | absent / vide | absent | Démarre en mode **isolé** (activé automatiquement) |
| `> 0` | `1` / `true` | absent | Démarre en mode **isolé** |
| `> 0` | `0` / `false` / `no` / `off` | absent | **Refus au démarrage** (configuration contradictoire) |
| `> 0` | `0` / `false` / `no` / `off` | présent | Démarre en mode **isolé** (la CLI prime sur l’environnement) |
| quelconque | valeur invalide (ex. `enabled`) | absent | **Refus au démarrage** (booléen invalide) |

Pour lever un conflit délai/isolation, choisissez l’une de ces options :

1. Retirer `PALIER_ISOLATE_SESSIONS` afin qu’un délai positif active automatiquement l’isolation.
2. Passer `--isolate-sessions` (ou `PALIER_ISOLATE_SESSIONS=1`) pour confirmer l’exécution isolée.
3. Passer `--run-timeout 0` (ou retirer `PALIER_RUN_TIMEOUT_S`) si vous souhaitez explicitement un worker partagé sans délai forcé.

**Protection anti-récursion** : le superviseur transmet son rôle à chaque enfant de session par un argument interne, sans modifier la politique d’isolation. Hériter de `PALIER_ISOLATED_CHILD=1` ne désactive ni la validation ni l’isolation lors d’un nouveau lancement.

## Référence des variables d’environnement

### Exécution et supervision

| Variable | Option CLI | Valeurs acceptées | Défaut | Rôle |
|---|---|---|---|---|
| `PALIER_WORKERS` | `--workers` | entier `1..=32` | `1` | Nombre de slots worker Python supervisés par Rust |
| `PALIER_RUNNER_THREADS` | — | entier `0..=64` (`0` = auto) | `0` (`min(16, max(4, cœurs))`) | Nombre maximal de threads acteurs partitionnés par worker Python |
| `PALIER_DUCKDB_IDLE_S` | — | flottant fini `>= 0` (`0` désactive le pool) | `15.0` | Secondes d’inactivité avant fermeture d’une connexion maître DuckDB en lecture seule |
| `PALIER_DUCKDB_MAX_PATHS` | — | entier `1..=1024` | `16` | Nombre maximal de chemins DuckDB par processus ; retrait des connexions inactives en premier |
| `PALIER_IPC_BUDGET_BYTES` | — | entier `1..=1073741824` | `67108864` | Budget en octets logiques pour les gros encodages Arrow concurrents ; un dépassement individuel passe seul |
| `PALIER_ISOLATE_SESSIONS` | `--isolate-sessions` | booléen | auto (`true` si délai `> 0`, sinon `false`) | Exécuter chaque session dans un processus Python dédié |
| `PALIER_RUN_TIMEOUT_S` | `--run-timeout` | entier `>= 0` (`0` désactive) | `0` | Durée maximale d’un tour en secondes avant annulation |
| `PALIER_CANCEL_GRACE_MS` | `--cancel-grace-ms` | entier `0..=60000` | `2000` | Millisecondes avant arrêt forcé d’un interpréteur isolé bloqué |
| `PALIER_CANCEL_ON_DISCONNECT` | — | booléen | `true` | Annuler le travail en cours quand le dernier onglet se déconnecte |
| `PALIER_WORKER_CHECKPOINT` | — | booléen | `true` (serveur) / `false` (worker autonome) | Conserver un état de reprise borné à 64 Kio en cas de redémarrage du worker |
| `PALIER_WATCH` | — | booléen | `true` sur boucle locale, `false` sinon | Recharger les sessions lors d’une modification du script, de `palier.toml` ou des imports locaux |
| `PALIER_INSPECT` | `--inspect` | booléen | `false` | Émettre les métadonnées d’inspection du graphe (`palier run` retire `PALIER_INSPECT` hérité et réserve `--inspect` à la boucle locale) |
| `PALIER_RESULT_MAX_BYTES` | — | entier `>= 1` | `2147483648` (2 Gio) | Budget disque en octets par processus Python pour les résultats SQL Parquet distants |
| `PALIER_MAX_PG_SNAPSHOTS` | — | entier `1..=1024` | `16` | Nombre maximal de transactions snapshot PostgreSQL simultanées par worker Python |
| `PALIER_TELEMETRY_LOG` | — | chemin de fichier | absent | Chemin JSONL optionnel des durées d’exécution (droits `0600`, liens symboliques refusés) |

### Capacité serveur, HTTP et authentification

| Variable | Valeurs acceptées | Défaut | Rôle |
|---|---|---|---|
| `PALIER_MAX_SESSIONS` | entier `1..=100000` | `500` | Nombre maximal de sessions suivies (éviction de la plus ancienne session détachée éligible) |
| `PALIER_MAX_SESSIONS_PER_IP` | entier `0..=100000` (`0` désactive) | `0` | Nombre maximal de sessions par adresse IP cliente |
| `PALIER_MAX_CONNECTIONS` | entier `1..=100000` | `2048` | Nombre maximal de connexions HTTP/WebSocket simultanées (`/health` et `/ready` exemptés ; délai d’en-têtes 15 s) |
| `PALIER_MAX_TABLE_BYTES` | entier `>= 0` (`0` désactive) | `0` | Budget mémoire en octets pour les tables locales en cache Rust |
| `PALIER_MAX_REMOTE_EXPORTS` | entier `1..=256` | `4` | Nombre maximal d’exports distants en flux simultanés par instance |
| `PALIER_MAX_REMOTE_PAGES` | entier `1..=256` | `8` | Nombre maximal de requêtes simultanées de pages distantes par instance |
| `PALIER_SESSION_TTL_S` | entier `>= 1` | `600` | Durée en secondes avant expiration d’une session détachée |
| `PALIER_DETACH_LIVE_S` | entier `>= 0` (`0` désactive) | `30` | Durée en secondes avant qu’une session détachée soit éligible à l’hibernation (point de reprise complet ≤ 64 Kio) |
| `PALIER_WS_PING_S` | entier `>= 1` | `20` | Intervalle de battement WebSocket en secondes |
| `PALIER_SHUTDOWN_GRACE_S` | entier `>= 1` | `5` | Délai en secondes partagé par les requêtes HTTP ouvertes et les commandes admises. L’arrêt des workers peut ensuite prendre autant de temps. |
| `PALIER_EXPORT_IDLE_MS` | entier `>= 1` | `30000` | Délai d’inactivité en millisecondes des exports distants en flux |
| `PALIER_RATE_LIMIT_RPS` | flottant fini `>= 0` (`0` désactive) | `0.0` | Limite de requêtes par seconde et par clé |
| `PALIER_BASE_PATH` | `/segment/...` | vide | Préfixe de montage des routes HTTP, statiques et WebSocket |
| `PALIER_FRAME_ANCESTORS` | origines `http`/`https` explicites ou `'self'` | absent | Politique CSP `frame-ancestors` |
| `PALIER_AUTH_MODE` | `none`, `headers`, `jwt` | `none` | Mode d’authentification |
| `PALIER_TRUSTED_PROXIES` | IP / CIDR séparés par des virgules | vide | Proxys de confiance pour le mode `headers` |
| `PALIER_PROXY_SECRET` | chaîne opaque (sensible) | absent | Secret partagé d’en-tête proxy pour le mode `headers` |
| `PALIER_JWT_SECRET` | chaîne opaque (sensible) | absent | Clé partagée HS256 pour le mode `jwt` (exclusive avec `PALIER_JWKS_FILE`) |
| `PALIER_JWKS_FILE` | chemin JSON JWKS non vide | absent | Clés publiques RSA locales pour le mode `jwt` RS256 |
| `PALIER_JWT_ISSUER` | chaîne | absent | Émetteur JWT (`iss`) attendu |
| `PALIER_JWT_AUDIENCE` | chaîne | absent | Destinataire JWT (`aud`) attendu |
| `PALIER_JWT_REQUIRE_EXP` | booléen | `false` | Exiger une revendication `exp` sur les JWT HS256 (RS256/JWKS exige toujours `exp`) |
| `PALIER_JWT_LEEWAY_S` | entier `0..=300` | `0` | Tolérance d’horloge en secondes pour `exp` et `nbf` |
| `PALIER_METRICS_TOKEN` | chaîne opaque (sensible) | absent | Jeton Bearer exigé sur `/metrics` lorsqu’il est défini |

### Surcharge de binaire et variables internes

Ces variables sont reconnues par Palier (elles ne déclenchent aucun avertissement) et servent au packaging, à l’outillage ou à l’IPC interne :

- `PALIER_SERVER` : chemin explicite vers l’exécutable `palier-server` utilisé par la CLI.
- `PALIER_PREBUILT_SERVER` : chemin de binaire précompilé utilisé par `hatch_build.py` lors de la construction d’une wheel.
- `PALIER_RESULT_DIR` : répertoire temporaire de résultats géré par `palier-server` ou le superviseur d’isolation.
- `PALIER_WORKER_HELLO` : drapeau interne de salutation (`1` pour un worker principal, `0` pour un enfant isolé).
- `PALIER_TABLE_SLICES` : drapeau interne de capacité IPC positionné par `palier-server`.
- `PALIER_ISOLATED_CHILD` : indicateur de diagnostic posé par le superviseur pour ses enfants de session ; retiré au premier niveau.
- `PALIER_STUDIO_ORIGIN`, `PALIER_STUDIO_ORIGINAL` : coordination interne de cadre et de thème posée par `palier theme <script>`.

## Migration

Lors de la mise à jour depuis une version 1.0.x antérieure, vérifiez vos profils shell, conteneurs et unités de service :

1. **Les valeurs invalides auparavant ignorées bloquent désormais le démarrage** : remplacez les valeurs telles que `PALIER_ISOLATE_SESSIONS=enabled`, `PALIER_WATCH=enabled`, `PALIER_CANCEL_ON_DISCONNECT=disabled`, `PALIER_WORKER_CHECKPOINT=disabled`, les `PALIER_CANCEL_GRACE_MS` négatifs ou supérieurs à `60000`, et les `PALIER_RESULT_MAX_BYTES` non numériques ou `<= 0` par des valeurs valides des tableaux ci-dessus.
2. **Les chaînes vides appliquent uniformément les valeurs par défaut** : `PALIER_WATCH=""` laisse la surveillance active (au lieu de la désactiver) et `PALIER_RESULT_MAX_BYTES=""` applique le défaut de 2 Gio (au lieu de provoquer une erreur lors de l’écriture d’une table distante).
3. **Un conflit entre délai positif et isolation désactivée bloque désormais le démarrage** : si un environnement hérité pose `PALIER_ISOLATE_SESSIONS=0` avec `--run-timeout > 0` ou `PALIER_RUN_TIMEOUT_S > 0`, retirez `PALIER_ISOLATE_SESSIONS=0`, ajoutez `--isolate-sessions`, ou passez `--run-timeout 0`.
4. **Scripts de lancement** : une erreur de configuration détectée par `palier run` renvoie le code 2, même si les versions antérieures laissaient le serveur la refuser avec le code 1.
