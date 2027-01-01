# Exploiter Palier

[English](../OPERATIONS.md) · [Accueil](README.md) · [Configuration d’exécution](CONFIGURATION.md) · [Erreurs applicatives](ERRORS.md) · [Compatibilité](COMPATIBILITY.md) · [Limites de confiance](THREAT_MODEL.md) · [Tables distantes](REMOTE_TABLES.md) · [Chat](CHAT.md)

Pour la personne qui déploie une application Palier : installer, identifier les utilisateurs, borner les ressources, lire les journaux, arrêter, sauvegarder, reprendre et revenir en arrière.

Le comportement de la bibliothèque décrit ici a été rejoué sous macOS, sur la boucle locale, avec des données fictives. Aucun vrai proxy inverse, fournisseur d’identité, orchestrateur de conteneurs, hôte Windows ou Linux n’y a pris part. Lancez les [contrôles de déploiement](#contrôler-votre-déploiement) sur votre installation. Les commandes supposent un shell POSIX.

## Qui fait quoi

| Sujet | Palier | Vous |
|---|---|---|
| Code | Exécute votre script | Le relire : il a les droits de son processus. Voir [Application](THREAT_MODEL.md#application) |
| TLS et connexion | Sert du HTTP simple ; lit l’identité dans des en-têtes de confiance ou un JWT | TLS, authentification, en-têtes de sécurité, limites de requêtes |
| Autorisations | Fournit `ctx.user` | Contrôler les lignes et les actions dans la source de données et dans chaque commande |
| Ressources | Budgets de sessions, de connexions, d’envois et de résultats | Limites de processeur, de mémoire et de disque ; délais et plafonds de coût des bases |
| Journaux | Écrit sur la sortie standard et la sortie d’erreur | Collecte, expurgation, accès, conservation |
| Données | Sessions en mémoire ; historique de chat SQLite facultatif | Sauvegardes, transactions, rapprochement, essais de restauration |

## Installer depuis un fichier wheel

Créez un environnement virtuel par version installée, pour garder la précédente disponible en cas de [retour arrière](#revenir-en-arrière). `WHEEL` désigne le fichier que vous avez construit ou reçu. Une version candidate n’est pas dans l’index des paquets, même si une version publiée porte le même numéro.

```sh
WHEEL=/path/to/palier-VERSION-py3-none-PLATFORM.whl
RELEASE=/srv/palier/releases/candidate-1
shasum -a 256 "$WHEEL"            # sha256sum on Linux
python3 -m venv "$RELEASE"
"$RELEASE/bin/python" -m pip install "${WHEEL}[data]"
"$RELEASE/bin/python" -m pip freeze > "$RELEASE/requirements.txt"
ln -sfn "$RELEASE" /srv/palier/current
```

- La dernière commande rend cette version courante. Pour une mise à jour, ne la lancez qu’à l’étape 4 de [Arrêter et mettre à jour](#arrêter-et-mettre-à-jour).
- Conservez l’empreinte avec la version installée : deux constructions peuvent porter le même numéro.
- Indiquez entre crochets les options utiles à votre application (`data`, `duckdb`, `postgres`, `bigquery`, `plotly`). Voir [Installation](README.md#installation). pip télécharge les dépendances depuis l’index configuré.
- Installer un wheel par-dessus le même numéro de version ne change rien sans `--force-reinstall`. Un environnement neuf évite la question.

Vérifiez quelle copie s’exécute, sans code source sur le chemin :

```sh
unset PYTHONPATH PALIER_SERVER
/srv/palier/current/bin/palier --version
/srv/palier/current/bin/python -I -c "import palier; print(palier.__file__)"
```

## Lancer le service

Déployez d’abord cette application jetable, sous le nom `app.py`. Elle affiche l’identité que Palier reçoit de votre proxy.

```python
import palier as p

p.page(title="Contrôle du déploiement")
quantity = p.slider("Quantité", 1, 100, 4, key="n")
p.metric("Montant", p.derived(lambda: quantity() * 25), format="EUR")

@p.query(inputs={})
async def identity(ctx):
    return f"user={ctx.user.id or '(anonymous)'} roles={','.join(ctx.user.roles)}"

p.text(identity)
```

```sh
cd /srv/palier/app
PALIER_WATCH=0 TMPDIR=/srv/palier/tmp /srv/palier/current/bin/palier run --no-uv --port 8600 app.py
```

- `--no-uv` conserve l’environnement que vous avez figé. Sinon, `uv` peut résoudre les dépendances PEP 723 au démarrage. Sous POSIX, envoyez un seul `SIGTERM` au processus `palier run` que vous avez lancé : `uv` le transmet au lanceur imbriqué. Viser tout le groupe peut forcer l’arrêt. Testez ensemble votre superviseur et votre lanceur.
- `PALIER_WATCH=0` évite qu’un fichier modifié recharge toutes les sessions (par défaut, la surveillance est active sur la boucle locale et désactivée hors boucle locale). Dès réception de la demande d’arrêt, les workers ignorent les rechargements en attente, mais ne peuvent pas annuler un rechargement déjà commencé. Cela ne fige pas le code. Un worker redémarré et chaque nouvelle session avec `--isolate-sessions` ou `--run-timeout` relisent les fichiers. Utilisez un répertoire immuable par version ; sinon deux versions peuvent servir en même temps.
- Donnez à chaque instance un `TMPDIR` privé et existant (`TMP` ou `TEMP` sous Windows). Si le dossier manque, le démarrage échoue avec une erreur `upload_dir`.
- `palier run` crée un dossier privé pour les envois et les résultats paginés. Il supprime uniquement ce dossier à la sortie de `palier-server`, même après un `SIGKILL` du serveur. Il ne parcourt jamais `TMPDIR` et ne déduit rien des PID. Pour une supervision séparée, utilisez `tools/operations/instance_tmp.py` ou un service systemd avec `PrivateTmp=yes` et `KillMode=control-group` :

```sh
cd /srv/palier/app
PALIER_WATCH=0 python3 tools/operations/instance_tmp.py --parent /srv/palier/tmp -- \
  /srv/palier/current/bin/palier run --no-uv --port 8600 app.py
```

  `instance_tmp.py` crée un dossier `0700` dédié sous `--parent`, refuse un parent absent ou lien symbolique, transmet `SIGTERM`/`SIGINT` et ne supprime que le dossier qu’il a créé (vérifié par périphérique et inœud) après la fin de son enfant. Limites : si `instance_tmp.py` lui-même reçoit `SIGKILL` ou en cas de coupure matérielle, son nettoyage ne s’exécute pas ; si `palier run` seul reçoit `SIGKILL`, `palier-server` reste dans sa session (utilisez `SIGTERM` ou un superviseur à cgroup tel que systemd `KillMode=control-group`).
- Utilisez un compte système dédié, propriétaire du strict nécessaire. L’isolation des processus ne change pas ce compte.
- `palier run --help` liste les options de processus. `--isolate-sessions`, `--run-timeout` et `--cancel-grace-ms` sont expliquées dans [Application](THREAT_MODEL.md#application).

## Identité et proxy

| `PALIER_AUTH_MODE` | Qui nomme l’utilisateur | Usage |
|---|---|---|
| `none` (défaut) | Personne | Une personne de confiance, sur la boucle locale |
| `headers` | Des en-têtes posés par votre proxy | Un proxy ou une passerelle d’identité connecte les utilisateurs |
| `jwt` | `Authorization: Bearer` ou le cookie `palier_token` | Votre plateforme délivre des jetons |

Les règles de confiance sont dans [Utilisateurs et données](THREAT_MODEL.md#utilisateurs-et-données) et [Déploiement HTTP](THREAT_MODEL.md#déploiement-http).

### Adresse d’écoute

Sur une adresse de bouclage, Palier ne répond qu’aux noms `Host` `localhost`, `127.0.0.1` et `[::1]`. Un proxy qui conserve le `Host` public reçoit `403 unknown host`. Préférez une adresse privée que seul le proxy peut joindre, ce qu’imposent un pare-feu ou un réseau de conteneurs :

```sh
PALIER_AUTH_MODE=headers \
PALIER_TRUSTED_PROXIES=10.0.0.5/32 \
PALIER_PROXY_SECRET="$(cat /run/secrets/palier-proxy)" \
/srv/palier/current/bin/palier run --no-uv --host 10.0.0.10 --port 8600 app.py
```

- Définissez les deux réglages de confiance quand c’est possible. Hors boucle locale, le mode `headers` refuse de démarrer sans au moins un des deux.
- Sur la boucle locale sans aucun des deux, tout processus local peut se donner n’importe quelle identité.
- Les adresses IPv6 mappées IPv4 (comme `::ffff:10.0.0.5` lors d’une écoute sur `::`) sont normalisées en IPv4 avant comparaison avec `PALIER_TRUSTED_PROXIES`.
- Si le proxy doit joindre Palier par la boucle locale, il doit envoyer `Host: 127.0.0.1:8600` et un `Origin` correspondant. Le contrôle d’origine de Palier ne protège alors plus rien : le proxy doit refuser lui-même les origines étrangères.

### Ce que le proxy doit faire

1. Exiger une connexion. Une requête qui passe le contrôle de confiance sans en-tête d’identité est acceptée comme **anonyme**, pas refusée. Vérifiez `ctx.user.authenticated` avant d’afficher des données privées.
2. Retirer tous les en-têtes d’identité envoyés par le navigateur, puis poser ceux que vous utilisez. Palier prend le premier en-tête non vide de chaque ligne : un nom prioritaire laissé en place permet au navigateur de l’emporter sur votre valeur.

| Valeur | En-têtes, par ordre de priorité |
|---|---|
| Identifiant | `X-Forwarded-User`, `X-Auth-Request-User` |
| Courriel, qui sert aussi d’identifiant sans en-tête d’utilisateur | `X-Forwarded-Email`, `X-Auth-Request-Email` |
| Nom affiché | `X-Forwarded-Preferred-Username`, `X-Auth-Request-Preferred-Username`, `X-Forwarded-Name` |
| Rôles, séparés par des virgules ou des points-virgules | `X-Forwarded-Groups`, `X-Auth-Request-Groups`, `X-Forwarded-Roles` |

3. Envoyer `X-Palier-Proxy-Secret` quand un secret est configuré.
4. Conserver le `Host` et l’`Origin` du navigateur, et transmettre la mise à niveau WebSocket sur `/ws`.
5. Remplacer `X-Forwarded-For` au lieu de le compléter. Lorsque `PALIER_TRUSTED_PROXIES` est défini, Palier parcourt `X-Forwarded-For` de droite à gauche en ignorant les proxys de confiance pour identifier l’IP cliente (limite de débit et plafond de sessions par IP).
6. Bloquer `/metrics`, ou définir `PALIER_METRICS_TOKEN`.

Un point de départ pour nginx, **non exécuté** pour ce guide. `$login` doit venir de votre module d’authentification. nginx n’envoie pas un en-tête dont la valeur est vide.

```nginx
map $http_upgrade $connection_upgrade { default upgrade; '' close; }

# Inside your authenticated TLS server block.
location = /metrics { return 404; }
location / {
    client_max_body_size 10m;  # p.upload takes 10 MiB per file unless max_bytes says otherwise
    proxy_pass http://10.0.0.10:8600;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $connection_upgrade;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Palier-Proxy-Secret "replace-with-your-secret";
    proxy_set_header X-Forwarded-User $login;
    proxy_set_header X-Auth-Request-User "";
    proxy_set_header X-Forwarded-Email "";
    proxy_set_header X-Auth-Request-Email "";
    proxy_set_header X-Forwarded-Preferred-Username "";
    proxy_set_header X-Auth-Request-Preferred-Username "";
    proxy_set_header X-Forwarded-Name "";
    proxy_set_header X-Forwarded-Groups "";
    proxy_set_header X-Auth-Request-Groups "";
    proxy_set_header X-Forwarded-Roles "";
}
```

### Jetons et révocation

En mode `jwt`, définissez `PALIER_JWT_SECRET` ou `PALIER_JWKS_FILE`, avec `PALIER_JWT_ISSUER` et `PALIER_JWT_AUDIENCE`. Délivrez des jetons courts **avec `exp`** : RS256 exige toujours `exp`, tandis que HS256 accepte par défaut les jetons sans `exp` (avec avertissement au démarrage) sauf si `PALIER_JWT_REQUIRE_EXP=1` est défini. Le service qui pose le cookie `palier_token` est responsable de `Secure`, `HttpOnly` et `SameSite`.

L’identité est contrôlée à l’arrivée d’une connexion ou d’une requête HTTP. En mode `jwt`, un WebSocket ouvert authentifié par un jeton portant `exp` est fermé par connexion à l’échéance (code de fermeture `4401`, motif `token expired`), ce qui bloque tout nouvel événement et envoi sur cette connexion ; la reconnexion avec un jeton renouvelé de même identité et mêmes rôles reprend la session sans rejouer de commande. L’application de `exp` n’assure pas une révocation en ligne avant l’échéance, et en mode `headers` les en-têtes proxy ne portent pas d’expiration : un WebSocket déjà ouvert reste actif jusqu’à sa fermeture par le proxy ou le redémarrage du serveur. Si l’accès doit cesser immédiatement, contrôlez les droits courants dans la source de données à chaque lecture et à chaque commande, puis fermez la connexion sur le proxy ou redémarrez l’instance.

Le serveur refuse la reprise par un autre compte (403). Après une coupure anormale, le navigateur vérifie la session via `GET /session-check`. Transmettez la même identité et le même préfixe que pour le WebSocket. En cas de changement de propriétaire confirmé, il abandonne l’ancienne session et ses saisies. Une panne réseau ne suffit pas à établir ce changement.

Une saisie locale encore en file peut reprendre si l’identité et le contrôle correspondent. Une modification déjà transmise sans accusé de réception peut avoir été appliquée : vérifiez la valeur après reconnexion. La rejouer systématiquement pourrait écraser une édition plus récente d’un autre onglet. Une commande n’est jamais renvoyée automatiquement.

## Limites et quotas

| Objet | Défaut | Réglage |
|---|---|---|
| Sessions par instance. Éviction de la plus ancienne session détachée éligible, sinon 503 | 500 | `PALIER_MAX_SESSIONS` |
| Sessions par adresse IP cliente (0 désactive le plafond par IP) | 0 (désactivé) | `PALIER_MAX_SESSIONS_PER_IP` |
| Durée de conservation d’une session déconnectée | 600 s | `PALIER_SESSION_TTL_S` |
| Grâce minimale avant hibernation conditionnelle (0 désactive l’hibernation) | 30 s | `PALIER_DETACH_LIVE_S` |
| Connexions simultanées. `/health` et `/ready` sont **exemptés** pour rester joignables à saturation | 2048 | `PALIER_MAX_CONNECTIONS` |
| Délai de lecture des en-têtes HTTP (protection slowloris) | 15 s | fixe |
| Budget mémoire du cache de tables locales en Rust (0 désactive le contrôle à l’admission) | 0 (désactivé) | `PALIER_MAX_TABLE_BYTES` |
| Requêtes par seconde pour les pages de table, les exports de table, les ressources et les envois, par utilisateur, adresse cliente ou session. Rafale : deux fois le débit, au moins 10 | illimité | `PALIER_RATE_LIMIT_RPS` |
| WebSockets ouverts en même temps sur une session. Le suivant reçoit 503 | 16 | fixe |
| Un fichier envoyé | 10 Mio, au plus 100 Mio | `p.upload(max_bytes=...)` |
| Envois conservés en même temps | 200 Mio par session, 512 Mio par instance | fixe |
| Résultats SQL paginés sur disque | 2 Gio par processus Python | `PALIER_RESULT_MAX_BYTES` |
| Transactions snapshot PostgreSQL simultanées par worker | 16 | `PALIER_MAX_PG_SNAPSHOTS` |
| Exports simultanés de tables paginées | 4 par instance, 2 par session | `PALIER_MAX_REMOTE_EXPORTS` |
| Requêtes simultanées de pages de tables distantes | 8 par instance | `PALIER_MAX_REMOTE_PAGES` |
| Texte et pièces jointes du chat | voir [Fichiers et limites](CHAT.md#fichiers-et-limites) | |

L’admission ne sacrifie pas une session détachée avec événement, téléversement ou lecture distante en cours pour libérer une place. Une table locale dépassant le budget du cache Rust est refusée **avant** publication de son URL, sans arrêter le worker ni les autres sessions. Prévoyez une marge pour les index de tri, projections, tampons IPC et pilotes.

Après la grâce, consultez `hibernation_blocked` sur `/metrics` : `event`, `reader`, `upload`, `work`, `recovery` ou `checkpoint`. Un point de reprise absent, partiel ou périmé n’autorise pas l’hibernation. Le TTL reste une échéance ferme. `outstanding_events` compte les événements admis et les effets encore actifs. Une hausse de `lost_events` appelle un rapprochement des reçus, pas une répétition automatique. `stale_worker_frames` compte les réponses obsolètes ignorées ; `publication_failures` les références locales refusées. `table_ipc_bytes` mesure les envois de tables entières avant déduplication, pas la mémoire résidente.

Palier ne borne pas le processeur, la mémoire totale, le nombre de clics, la durée d’un calcul sans `--run-timeout`, les octets lus par une base, ni la taille des fichiers de chat et de télémétrie. Utilisez les limites du système ou du conteneur, la limitation de débit du proxy, les délais de requête des bases et, pour BigQuery, `maximum_bytes_billed`. Avec `--isolate-sessions`, chaque session est un processus : ajustez `PALIER_MAX_SESSIONS` à votre mémoire. Pour du code Python synchrone intensif en CPU, lancez plusieurs `--workers` (processus Python séparés) et placez les entrées/sorties lentes dans `@p.query` ou `@p.command`.

## Réglages

Les réglages oui/non lisent `1`, `true`, `yes`, `on` et `0`, `false`, `no`, `off`. Tout autre mot arrête le serveur au démarrage, comme un nombre ou un choix invalide. Un nom `PALIER_*` inconnu ne donne qu’un avertissement : lisez-le, une limite mal orthographiée est une limite absente. Règles exactes : [configuration d’exécution](CONFIGURATION.md#règles-de-lecture).

### Accès

| Variable | Défaut | Rôle |
|---|---|---|
| `PALIER_AUTH_MODE` | `none` | `none`, `headers` ou `jwt` |
| `PALIER_TRUSTED_PROXIES` | vide | Adresses IP ou plages CIDR, séparées par des virgules, autorisées à envoyer des en-têtes d’identité |
| `PALIER_PROXY_SECRET` | absent | Valeur exigée de `X-Palier-Proxy-Secret` |
| `PALIER_JWT_SECRET` | absent | Clé HS256. Le mode `jwt` exige cette clé ou le fichier JWKS, pas les deux |
| `PALIER_JWKS_FILE` | absent | Clés publiques RS256 locales, lues au démarrage. Redémarrer pour les renouveler |
| `PALIER_JWT_ISSUER` | absent | Valeur exigée de `iss` |
| `PALIER_JWT_AUDIENCE` | absent | Valeur exigée de `aud` |
| `PALIER_JWT_REQUIRE_EXP` | désactivé | Exiger `exp` sur les JWT HS256 (RS256/JWKS exige toujours `exp`) |
| `PALIER_JWT_LEEWAY_S` | 0 | Tolérance d’horloge en secondes pour `exp` et `nbf`, de 0 à 300 |
| `PALIER_METRICS_TOKEN` | absent | Jeton Bearer de `/metrics`. Sans lui, seules les requêtes locales directes passent |
| `PALIER_BASE_PATH` | racine | Préfixe tel que `/reports/` : lettres, chiffres, `-` et `_` |
| `PALIER_FRAME_ANCESTORS` | aucun | `'self'` ou origines, séparées par des espaces, autorisées à intégrer l’application |

### Capacité

| Variable | Défaut | Rôle |
|---|---|---|
| `PALIER_WORKERS` | 1 | Processus Python, de 1 à 32. Équivaut à `--workers` |
| `PALIER_RUNNER_THREADS` | 0 (auto) | Threads d’acteurs réutilisés par worker, de 0 (`min(16, max(4, nb_cœurs))`) à 64 |
| `PALIER_MAX_SESSIONS` | 500 | De 1 à 100000 |
| `PALIER_MAX_SESSIONS_PER_IP` | 0 (désactivé) | Nombre maximal de sessions par IP cliente, de 0 à 100000 |
| `PALIER_MAX_CONNECTIONS` | 2048 | De 1 à 100000 (`/health` et `/ready` exemptés) |
| `PALIER_MAX_TABLE_BYTES` | 0 (désactivé) | Budget mémoire en octets pour les tables locales en cache Rust (0 désactive le contrôle à l’admission) |
| `PALIER_MAX_REMOTE_EXPORTS` | 4 | Exports distants en flux simultanés par instance, de 1 à 256 |
| `PALIER_MAX_REMOTE_PAGES` | 8 | Requêtes simultanées de pages distantes par instance, de 1 à 256 |
| `PALIER_MAX_PG_SNAPSHOTS` | 16 | Transactions snapshot PostgreSQL simultanées par worker, de 1 à 1024 |
| `PALIER_SESSION_TTL_S` | 600 | Secondes, au moins 1 |
| `PALIER_DETACH_LIVE_S` | 30 | Secondes minimales avant hibernation avec point de reprise complet (0 désactive l’hibernation) |
| `PALIER_DUCKDB_IDLE_S` | 15 | Secondes pendant lesquelles une connexion DuckDB en lecture seule du pool reste ouverte avant de libérer le verrou fichier (0 désactive le pool) |
| `PALIER_DUCKDB_MAX_PATHS` | 16 | Nombre maximal de chemins DuckDB par processus ; retrait des connexions inactives en premier |
| `PALIER_IPC_BUDGET_BYTES` | 67108864 | Budget en octets logiques pour les gros encodages Arrow concurrents ; un dépassement individuel passe seul |
| `PALIER_RATE_LIMIT_RPS` | 0 (désactivé) | Zéro ou plus |
| `PALIER_RESULT_MAX_BYTES` | 2147483648 | Octets par processus Python, au moins 1 |

### Calculs et connexions

| Variable | Défaut | Rôle |
|---|---|---|
| `PALIER_ISOLATE_SESSIONS` | absent | Absent : isolation seulement avec un délai de calcul. Oui : active. Non : désactivée, et le serveur refuse de démarrer si un délai de calcul est aussi réglé sans `--isolate-sessions` |
| `PALIER_RUN_TIMEOUT_S` | 0 (désactivé) | Secondes entières. Équivaut à `--run-timeout` |
| `PALIER_CANCEL_GRACE_MS` | 2000 | De 0 à 60000, sessions isolées. Équivaut à `--cancel-grace-ms` |
| `PALIER_CANCEL_ON_DISCONNECT` | activé | Annule le travail en attente quand le dernier navigateur part |
| `PALIER_WS_PING_S` | 20 | Secondes entre deux pings WebSocket, au moins 1 |
| `PALIER_EXPORT_IDLE_MS` | 30000 | Coupe un export paginé dont le client ne lit plus |
| `PALIER_SHUTDOWN_GRACE_S` | 5 | Secondes, au moins 1. Voir [Arrêter et mettre à jour](#arrêter-et-mettre-à-jour) |

### Fichiers et processus

| Variable | Défaut | Rôle |
|---|---|---|
| `PALIER_WATCH` | activé sur boucle locale, désactivé hors boucle locale | Recharge les sessions quand le script, `palier.toml` ou un import local change |
| `PALIER_WORKER_CHECKPOINT` | activé | Restaure les contrôles après la panne d’un worker |
| `PALIER_TELEMETRY_LOG` | absent | Chemin d’un journal par calcul. Voir [Journaux](#journaux-et-expurgation) |
| `PALIER_SERVER` | serveur fourni | Chemin d’un autre exécutable serveur. Laissez-la absente |

### Hors exploitation

- Variables internes, posées par Palier : `PALIER_INSPECT` (utilisez `--inspect`), `PALIER_ISOLATED_CHILD`, `PALIER_RESULT_DIR`, `PALIER_STUDIO_ORIGIN`, `PALIER_STUDIO_ORIGINAL`, `PALIER_TABLE_SLICES`, `PALIER_WORKER_HELLO`.
- Construction et tests seulement : `PALIER_PREBUILT_SERVER`, `PALIER_TEST_BROWSER_LOCALE`, `PALIER_TEST_DSN`, `PALIER_TEST_PG_BIN`.

## Journaux et expurgation

- La sortie standard porte l’adresse d’écoute. La sortie d’erreur porte les messages `palier:` et tout ce que votre code affiche.
- Il n’y a pas de journal d’accès. Une erreur applicative laisse sa référence, son type et sa position dans le code, sans le message de l’exception. Chaque worker limite les répétitions. Surveillez `palier_app_errors_total` dans Prometheus ou `app_errors` en JSON.
- Les visiteurs voient un texte fixe, jamais l’exception : voir [erreurs applicatives](ERRORS.md). N’utilisez pas `--inspect` sur un service dont la sortie est collectée : les traces peuvent contenir des données.
- `PALIER_TELEMETRY_LOG` ajoute une ligne JSON par calcul : heure, identifiant de session raccourci, identifiant d’utilisateur, durée, nombres de nœuds et identifiant de trace. Le fichier est créé avec les droits 0600 et tourne à 10 Mio, avec un seul fichier précédent. Ce sont des données personnelles.
- Les journaux du proxy enregistrent souvent `/ws?sid=...` et `/table/SESSION/...`. Traitez un identifiant de session comme un secret : en mode `none`, il suffit pour reprendre la session. Ne journalisez ni `Authorization`, ni les cookies, ni le secret du proxy.

Palier n’expurge rien, et aucun motif ne trouve tous les secrets. Ne partagez pas un journal brut. Ne partagez que les lignes dont la forme est connue, sans leur texte libre. Enregistrez sous `share_log.py` :

```python
import re
import sys

MESSAGE = (r"palier: (?:worker \d+ failed|cannot restart worker \d+|cache invalidation for worker \d+ failed"
           r"|could not close evicted session|could not cancel session run|could not close a session"
           r"|the Python worker is not answering|unreadable table|unreadable table slice)")
KEEP = [  # the form of a whole line, and what is copied from it
    (r"(palier: E-[0-9A-F]{8}) \S+.*", r"\1"),
    (r"palier: worker \d+ stopped; restarting", r"\g<0>"),
    (r"palier: (?:shutdown grace expired|forced shutdown); pending command outcomes unknown\. Check application receipts before retrying\.", r"\g<0>"),
    (rf"({MESSAGE}): .*", r"\1"),
    (r"(palier: warning: unrecognized environment variable\(s\)).*", r"\1"),
    (r"(palier: warning: PALIER_AUTH_MODE=(?:none on a non-loopback address|jwt with HS256 accepts tokens without an 'exp' claim)).*", r"\1"),
    (r"((?:palier run|palier worker|Error): \"?invalid PALIER_)\w+\b.*", r"\1SETTING"),
    (r"(palier run: conflicting configuration): .*", r"\1"),
    (r"(Error: Os \{ code: \d+),.*", r"\1 }"),
]

sys.stdout.reconfigure(encoding="utf-8")
left_out = 0
for line in open(sys.argv[1], encoding="utf-8", errors="replace"):
    for form, copied in KEEP:
        if found := re.fullmatch(form, line.strip()):
            print(found.expand(copied))
            break
    else:
        left_out += 1
print(f"{left_out} line(s) left out", file=sys.stderr)
```

```sh
python3 share_log.py palier.log > palier.shared.log
```

Sont copiés : les références d’erreur, quelques messages fixes de supervision et les catégories d’erreur de configuration, sans valeurs, noms applicatifs ni chemins. Les lignes non reconnues sont écartées et comptées. Un programme peut imiter une ligne de service : relisez le résultat avant tout partage. Le script ne lit pas les journaux du proxy : n’en exportez que l’heure, la méthode et le statut, car les chemins portent des identifiants de session.

## Santé et supervision

| Route, sous `PALIER_BASE_PATH` | Signification |
|---|---|
| `/health` | Le processus serveur répond |
| `/ready` | 200 quand un worker Python est prêt, 503 au démarrage ou à l’arrêt |
| `/metrics` | JSON, ou texte Prometheus avec `?format=prometheus` |

`/ready` reste à 200 quand votre application échoue sur toutes les pages : ajoutez un contrôle qui ouvre la page et lit une valeur connue. Surveillez `worker_exits`, `total_sessions` par rapport à `max_sessions`, `rate_limited_requests` et `upload_bytes`. La sonde d’une instance sur la boucle locale doit utiliser un `Host` de bouclage.

## Arrêter et mettre à jour

Pour décider de prendre une nouvelle version, suivez [Décider d’une montée de version](COMPATIBILITY.md#décider-dune-montée-de-version).

**Le délai d’arrêt n’est pas un reçu.** Au premier `SIGTERM` (POSIX) ou Ctrl+C, le serveur natif cesse d’admettre les événements et ferme les WebSockets. Les requêtes HTTP ouvertes et les commandes déjà admises disposent ensemble de `PALIER_SHUTDOWN_GRACE_S` secondes au maximum pour finir. Cela vaut pour les commandes synchrones et `async`, avec ou sans isolation des sessions. La sortie des workers peut ensuite prendre autant de temps. Prévoyez plus du double de ce délai avant l’arrêt forcé par l’orchestrateur. Un second signal force l’arrêt et peut laisser le dossier d’envois.

1. Sur le proxy, cessez d’envoyer des utilisateurs vers l’instance.
2. Relevez les écritures en cours et leurs identifiants d’intention dans votre application.
3. Envoyez `SIGTERM` à `palier run` lui-même, pas à tout le groupe de processus. Attendez sa sortie.
4. Faites pointer `current` vers la nouvelle version et démarrez-la.
5. Passez les [contrôles](#contrôler-votre-déploiement), puis rouvrez l’accès.

Un refus explicite avant admission signifie que la commande n’a pas été exécutée. Une connexion fermée, une vue au repos ou un code de sortie 0 ne disent rien de l’écriture. Si le délai expire (`outcomes unknown`), qu’un worker s’arrête brutalement ou qu’une réponse se perd, cherchez le reçu durable de l’application pour le même compte, la même opération et le même `ctx.intent_id`. Enregistrez-le dans la transaction qui effectue la modification, comme dans [la réservation](../../examples/reactive/reservations.py). Sans reçu, vérifiez auprès du système qui effectue l’écriture : elle peut encore aboutir. Ne recliquez pas pour le savoir : un nouveau clic crée une nouvelle intention.

## Sauvegarder et restaurer

À sauvegarder :

- le dossier de l’application : script, modules locaux, `palier.toml`, CSS, composants et fichiers de données ;
- le wheel, son empreinte et `requirements.txt` ;
- vos réglages, les secrets restant dans votre gestionnaire de secrets plutôt que dans la sauvegarde ;
- la base du chat, si vous utilisez `p.chat_store` ;
- vos bases métier, avec leurs propres outils.

Les sessions et les points de reprise sont en mémoire et ne se sauvegardent pas. `TMPDIR` ne contient rien à garder.

La base du chat utilise le journal WAL de SQLite : copier seulement le fichier principal peut perdre les derniers messages. Faites une sauvegarde à chaud. Enregistrez sous `backup_chat.py` :

```python
import sqlite3
import sys
from pathlib import Path

source, target = Path(sys.argv[1]), Path(sys.argv[2])
if not source.is_file() or target.exists():
    sys.exit("Need an existing database and a new backup path.")
database, copy = sqlite3.connect(source), sqlite3.connect(target)
database.backup(copy)
print(copy.execute("PRAGMA integrity_check").fetchone()[0])
copy.close()
database.close()
```

```sh
umask 077
python3 backup_chat.py chat.palier.sqlite3 "/backups/chat-$(date +%Y%m%d-%H%M).sqlite3"
```

Pour restaurer :

1. Arrêtez le service.
2. Mettez de côté **ensemble** la base et ses fichiers `-wal` et `-shm`. Un ancien `-wal` ne doit pas s’appliquer à un fichier restauré.
3. Copiez la sauvegarde sous le nom d’origine, propriété du compte de service, avec les droits 0600.
4. Démarrez, ouvrez l’historique et retrouvez la dernière conversation attendue.

La base SQLite du chat porte la version de schéma `PRAGMA user_version = 1` ; gardez tout de même la sauvegarde prise avant chaque mise à jour. Un `p.ChatStore` personnalisé a sa propre procédure.

## Reprendre après un incident

| Événement | Ce qui se passe | Que faire |
|---|---|---|
| Un worker meurt | Il redémarre. Un point de reprise peut restaurer les états simples. Même avec `PALIER_WORKER_CHECKPOINT=0`, le même onglet peut rétablir les contrôles compatibles si l’identité correspond ; pas les commandes, formulaires, envois ou sélections de table | Vérifier `worker_exits` et la sortie d’erreur |
| Le serveur ou l’hôte redémarre | Toutes les sessions sont perdues ; les navigateurs en reçoivent de nouvelles | Rapprocher les écritures qui étaient en cours |
| Le serveur est tué (`SIGKILL`, mémoire épuisée) | Si `palier run` reste actif, il nettoie son dossier. Un lancement direct ou un lanceur tué peut laisser des fichiers. | Utilisez systemd avec `PrivateTmp=yes` et `KillMode=control-group`. Ne supprimez jamais un dossier encore utilisé. |
| `palier run` est tué seul (`kill -9`, mémoire épuisée) | Son serveur a son propre groupe de processus et continue de répondre ; le démarrage suivant échoue avec `Address already in use` | Trouver `palier-server` avec `ps`, lui envoyer `SIGTERM`, puis démarrer. Un superviseur qui tue par groupe de processus ne l’atteint pas |
| Le résultat d’une écriture est inconnu | Une réponse perdue ne prouve pas l’échec | Vérifier dans le système de référence avant de répéter. Voir [Interactions](THREAT_MODEL.md#interactions) |
| Plusieurs instances derrière une même adresse | Elles ne partagent pas les sessions | Utiliser l’affinité de session ; une reconnexion ailleurs ouvre une nouvelle session |

## Revenir en arrière

```sh
ln -sfn /srv/palier/releases/PREVIOUS /srv/palier/current
```

Redémarrez le service, comparez l’empreinte conservée et passez les contrôles. Le numéro de version seul peut ne pas distinguer deux constructions. Les sessions sont perdues. Ne restaurez les données que si la version plus récente les a modifiées.

## Image de conteneur

Le `Dockerfile` du dépôt écoute sur `0.0.0.0` avec `PALIER_AUTH_MODE=none` (la surveillance des fichiers est désactivée par défaut hors boucle locale, et `docker_healthcheck.py` respecte `PALIER_BASE_PATH`). Réglez `PALIER_AUTH_MODE` (`headers` ou `jwt`) et les paramètres de confiance avant de l’exposer. L’image n’a été ni construite ni exécutée pour ce guide.

## Contrôler votre déploiement

Adaptez l’adresse publique et l’adresse privée. La valeur en fin de ligne est le statut attendu.

```sh
APP=https://app.example.org
ws_upgrade() {
  curl -s -o /dev/null -w '%{http_code}\n' --max-time 3 --http1.1 \
    -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
    -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' "$@"
}
curl -s -o /dev/null -w '%{http_code}\n' "$APP/metrics"                      # 403 or 404, or your login's refusal
ws_upgrade -H 'Origin: https://elsewhere.example' "$APP/ws"                     # 403, or your login's refusal
# From the proxy host, straight to Palier, pretending to be a user:
ws_upgrade -H 'X-Forwarded-User: intruder' http://10.0.0.10:8600/ws             # 403 with a proxy secret
```

Puis, dans l’ordre :

1. Depuis toute autre machine, l’adresse privée ne doit pas être joignable.
2. Connectez-vous à travers le proxy : l’application de contrôle affiche votre identifiant et vos rôles.
3. Envoyez votre propre en-tête `X-Forwarded-User` à travers le proxy, avec une extension du navigateur ou un `curl` connecté : l’application doit toujours afficher votre identifiant.
4. Passez le curseur à 7 : le montant affiche 175.00 € (175,00 € avec `[ui] locale = "fr"` dans `palier.toml`). Le WebSocket fonctionne alors de bout en bout.
5. Arrêtez puis relancez une fois, et restaurez une sauvegarde.

Refaites ces contrôles après chaque mise à jour et chaque changement du proxy.
