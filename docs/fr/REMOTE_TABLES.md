# Tables SQL au-delà de 100 000 lignes — Palier 1.0

[English](../REMOTE_TABLES.md) · [Accueil](README.md) · [Exploiter Palier](OPERATIONS.md#limites-et-quotas)

Par défaut, une table SQL ordinaire refuse de dépasser `max_rows` (100 000 lignes). Pour demander le résultat complet, choisissez un mode explicitement. Les modes paginés ne relancent pas un `LIMIT 100001` avant la vraie requête.

| Appel | Comportement |
| --- | --- |
| `p.table(vue)` | Projection ordinaire bornée, sauf si un budget est configuré sur la source. |
| `p.table(vue, remote=True)` | Résultat distant, même si la projection est petite. |
| `p.table(vue, remote="auto")` | Arrow local si la projection estimée tient dans 16 Mio et que son IPC réel tient aussi, sinon résultat distant. |
| `p.table(vue, max_local_bytes=8 << 20)` | Mode automatique avec un budget de 8 Mio. Un budget nul force le mode distant. |

Le budget porte sur le résultat transféré à Rust, pas sur les données scannées par l’entrepôt ni sur toute la mémoire du processus. Pour les sources SQL, `max_local_bytes`, `target_batch_bytes` et `result_ttl` sont aussi des arguments des pilotes et des options `[warehouses.nom]` dans `palier.toml`. Les budgets indiqués sur la table priment sur ceux de la source.

## Espace disque des résultats paginés

Le plafond par défaut est de **2 Gio par processus Python** pour les fichiers Parquet temporaires des résultats et de leurs variantes de tri/recherche, lecteurs ouverts et écritures en cours compris. Réglez ce plafond **par processus Python** avec `PALIER_RESULT_MAX_BYTES` (en octets). Le dépassement interrompt l’écriture et libère le fichier partiel sans supprimer les résultats actifs. Les fichiers de travail internes des moteurs SQL et les résultats conservés chez le fournisseur ne sont pas compris.

Dimensionnez l’espace disque selon le modèle de processus :

- **Workers partagés** (`--workers N`, isolation des sessions désactivée) : le plafond disque atteint au plus **`N × PALIER_RESULT_MAX_BYTES`**.
- **Sessions isolées** (`--isolate-sessions`, ou tout `--run-timeout > 0` qui active automatiquement l’isolation) : chaque session active possède son propre interpréteur Python enfant, son répertoire temporaire et son propre plafond `PALIER_RESULT_MAX_BYTES`. Multiplier seulement par `--workers` sous-estime alors le besoin : le pire cas atteint **le nombre de sessions actives (jusqu’à `PALIER_MAX_SESSIONS`, 500 par défaut) × `PALIER_RESULT_MAX_BYTES`**. À l’arrêt ou à l’expiration d’un enfant isolé (`PALIER_SESSION_TTL_S`), le superviseur supprime son dossier temporaire `session-*`.

Chaque lecture conserve ses droits, sa fraîcheur, sa sélection et son identifiant. Le partage porte sur les **octets identiques** à l’intérieur d’un même processus Python (pas entre enfants isolés), pas sur le texte SQL : il ne dispense pas de réexécuter la requête. Le flux est comparé à un fichier vivant compatible avant d’allouer une nouvelle copie. Deux créations simultanées peuvent réserver deux fichiers pendant l’écriture ; elles convergent à la publication. Le dernier lecteur libère le stockage.

## Limites par niveau (requête, session, processus Python, instance)

Les tables matérialisées locales et les tables paginées distantes ne partagent pas tous les mêmes quotas. Voir [Exploiter Palier](OPERATIONS.md#limites-et-quotas) pour les réglages d’exploitation globaux.

| Niveau | Réglage ou plafond | Défaut | Chemins concernés |
| --- | --- | --- | --- |
| Requête / calcul / job | `max_rows` / `max_local_bytes` | `100 000` lignes / `16 Mio` | Projections SQL locales (`remote=False`) et seuil automatique `remote="auto"` |
| Requête / calcul / job | Pages et trames d’export distantes | `500` lignes/page ; cible `1 Mio` (plafond `2 Mio`) par trame Arrow | Tables paginées distantes |
| Requête / calcul / job | Délais de tirage et d’inactivité client | `60 s` par lot tiré ; `PALIER_EXPORT_IDLE_MS=30000` ms | Lectures et exports distants |
| Requête / calcul / job | `PALIER_RUN_TIMEOUT_S` (`--run-timeout`) | `0` (désactivé ; active l’isolation des sessions si > 0) | Par exécution réactive |
| Requête / calcul / job | `maximum_bytes_billed` | absent (optionnel) | BigQuery, par job SQL (non cumulé sur la session) |
| Session | `result_ttl`, variantes, sélection | `300 s` ; `2` variantes récentes/résultat ; `256` clés / `16 384` positions | Grilles paginées distantes |
| Session | Exports paginés simultanés | `2` par session (HTTP 429 au-delà) | Exports distants uniquement (pas les exports matérialisés locaux) |
| Session | `PALIER_SESSION_TTL_S` | `600 s` | Conservation d’une session déconnectée avant nettoyage (dont arrêt de l’enfant isolé) |
| Processus Python | `PALIER_RESULT_MAX_BYTES` | `2 Gio` par processus Python | Spool Parquet, variantes, lecteurs ouverts et écritures en cours (`--workers` en mode partagé ; jusqu’à `PALIER_MAX_SESSIONS` en mode isolé) |
| Processus Python | Pool PostgreSQL | `min_size=1`, `max_size=8` par boucle (+1 connexion par résultat direct ouvert avec clé) | Pilote PostgreSQL |
| Instance (serveur Rust) | `PALIER_MAX_SESSIONS` / `PALIER_MAX_CONNECTIONS` | `500` sessions / `2048` connexions (`/health` et `/ready` exclus) | Toutes les sessions et connexions HTTP/WS |
| Instance (serveur Rust) | Lectures distantes simultanées | `8` places de pages, `4` places d’exports (`active_remote_exports` dans `/metrics`, HTTP 429 au-delà) | Tables paginées distantes uniquement |
| Instance (serveur Rust) | `PALIER_RATE_LIMIT_RPS` | `0` (désactivé) ; rafale `max(10, 2 × rps)`, HTTP 429 avec `Retry-After` | Pages et exports de tables **locaux et distants**, plus envois, par utilisateur/IP/session |
| Instance (serveur Rust) | Envois de fichiers | `10 Mio` par fichier (max `100 Mio`), `200 Mio`/session, `512 Mio`/instance | Téléversements |

**Écarts entre chemins locaux et paginés :**

- Les exports de tables matérialisées locales (`/export`, `/arrow`) n’utilisent pas le sémaphore des exports distants (`4` par instance, `2` par session) ; ils sont bornés par la taille de la projection (`max_rows` ou `max_local_bytes`), `PALIER_MAX_CONNECTIONS` et `PALIER_RATE_LIMIT_RPS`. Comme `PALIER_RATE_LIMIT_RPS` vaut `0` par défaut, activez-le en déploiement partagé si vous exposez des tables locales volumineuses.
- Le serveur Rust applique un délai maximal de 15 secondes pour la lecture des en-têtes HTTP (`header_read_timeout`) ; réglez les délais de corps de requête et la protection contre les clients lents au niveau du proxy inverse.
- Pour PostgreSQL, les lectures distantes (flux ou clé directe) et le curseur de données `remote="auto"` s’exécutent dans une transaction `REPEATABLE READ READ ONLY` : un petit résultat `remote="auto"` passe tout de même par ce curseur en lecture seule (après une estimation `EXPLAIN` hors transaction explicite), seule sa destination étant un Arrow local. Les lectures simples matérialisées (`remote=False`) s’exécutent hors transaction en lecture seule. Aucun chemin PostgreSQL ne fixe de `command_timeout` côté client : utilisez un rôle de base en lecture seule et réglez `statement_timeout` côté serveur.
- Pour BigQuery, `maximum_bytes_billed` n’a pas de plafond par défaut et s’applique par job ; définissez-le explicitement sur les sources facturées.

## Exemple

Installez `palier[remote]` pour DuckDB, `palier[remote,postgres]` ou `palier[remote,bigquery]` selon le pilote. Pour essayer sans entrepôt ni fichier de données, lancez `palier run examples/reactive/orders_sql.py` : [cet exemple](../../examples/reactive/orders_sql.py) génère trois millions de lignes avec DuckDB. Une connexion `database=":memory:"` est neuve à chaque requête.

Exemple avec une base DuckDB locale contenant une table `orders` :

```python
from pathlib import Path

import palier as p

database = Path(__file__).with_name("sales.duckdb")
source = p.sql.duckdb("orders", database=str(database))
orders = p.data(source).select("id", "region", "amount")
minimum = p.number("Montant minimum", 0, min=0)
visible = orders.where(amount=p.gte(minimum)).sort("amount", "id", descending=True)
table = p.table(visible, remote="auto", row_key="id", searchable=True)
p.metric("Commandes sélectionnées", p.derived(lambda: len(table.selection().keys)))
p.download("Exporter la vue", data=table.filtered, format="csv")
```

Le tri et la recherche du tableau s’appliquent à l’export, pas aux autres vues du graphe. Les cases cochées ne restreignent pas le téléchargement. Pour un instantané HTML hors ligne, publiez une projection ordinaire de taille maîtrisée, par exemple `p.table(visible.limit(5000))`.

Retirez `remote=True`, `remote="auto"` et les options de pagination automatique, dont `max_local_bytes` sur la source. `--max-table-rows` limite les lignes intégrées au HTML, pas celles que lit la requête SQL.

## Ce qui est figé

Chaque résultat possède une version opaque de session. Les pages, les sélections et l’export s’y rattachent. Une nouvelle projection repart sans sélection. La grille, le tri et la recherche portent sur **les lignes déjà autorisées** : appliquez les droits à la source ou dans `policy=`, jamais via le champ de recherche.

Les résultats distants expirent après `result_ttl` secondes (300 par défaut, à régler sur la source). Une nouvelle page ou un nouvel export sur une version expirée renvoie HTTP 410 ; une référence retirée de la session n’est plus accessible. Lors d’une reconnexion (y compris F5), Palier redemande les résultats expirés encore affichés. Cela peut lancer une nouvelle requête facturable. Les résultats valides sont conservés si leurs paramètres n’ont pas changé. Vous pouvez aussi appeler `vue.refresh()` dans une commande pour publier une nouvelle version. Palier ne rejoue pas la source sous une ancienne référence. Un export déjà ouvert garde son lecteur, tant que le pilote permet encore la lecture. La table Arrow locale, elle, suit la durée de vie de la vue.

Un résultat supplanté avant publication est libéré dès le départ de son dernier lecteur, sans attendre son expiration. Un tri suivi de la suppression ou du remplacement de sa colonne conserve l’ordre des valeurs d’origine, y compris avant une limite. Les clés de tri internes ne sont pas exportées.

### DuckDB

Utilisez `p.table(p.data(p.sql.duckdb("orders", database="orders-v42.duckdb")), remote=True, row_key="id")`. Chaque requête emprunte un curseur en lecture seule. `PALIER_DUCKDB_MAX_PATHS` limite le pool à 16 chemins par processus par défaut. Les connexions inactives expirent après `PALIER_DUCKDB_IDLE_S` (15 s ; 0 ferme au dernier usage). Une génération retirée bloque la réouverture du même chemin jusqu’au départ du dernier lecteur.

Sous Windows, même une connexion DuckDB inactive peut bloquer le remplacement du fichier. Pour le remplacer au même chemin dès la fin des lectures, réglez `PALIER_DUCKDB_IDLE_S=0` et attendez la fermeture de tous les lecteurs.

Avec `snapshot=False`, seules les tables physiques non qualifiées, sans colonne générée, valeur par défaut, tri explicite, limite ni SQL libre, peuvent être lues en direct. Palier vérifie que la clé est sans valeur nulle et strictement croissante dans l’ordre source. Le mode direct évite le Parquet applicatif, pas les calculs ni les fichiers temporaires de tri. Sinon, un instantané privé préserve l’ordre source ; les clés invalides sont refusées.

Préférez des fichiers immuables versionnés. Un changement détecté par l’inode, la date de modification ou la taille fait expirer la référence directe (HTTP 410), sans réexécution silencieuse. Les métadonnées ne prouvent pas l’immuabilité. Utilisez `snapshot=True` pour une source mutable. En XLSX direct, les colonnes concernées sont vérifiées sur **toutes les lignes filtrées** avant l’envoi des en-têtes, sur le même curseur. Le CSV n’impose pas cette passe.

En mode automatique, `EXPLAIN` fournit une estimation avant lecture. Faute d’estimation exploitable, le moteur choisit le mode distant. Si la projection dépasse la prévision, les lots déjà lus et la suite du **même lecteur Arrow** alimentent un Parquet temporaire privé. Il n’y a pas de deuxième exécution de la projection.

En mode instantané, le worker termine ce fichier avant la première page. Il conserve au plus deux variantes récentes de tri et recherche par résultat. Les demandes identiques attendent le même calcul ; les pages des autres variantes restent disponibles. Prévoyez du disque pour le fichier, les variantes, les lecteurs encore ouverts et les tris temporaires. Une modification ultérieure de la source ne modifie pas le fichier.

Palier marque les colonnes DuckDB `TIMESTAMP_NS` pour que la grille, le CSV et le HTML local affichent `infinity` et `-infinity` plutôt que des dates en 2262 ou 1677. Si la vue contient une de ces valeurs, Palier refuse l’export XLSX avant l’envoi du fichier. Utilisez `CAST(ts AS VARCHAR)` pour conserver le texte ou `WHERE isfinite(ts)` pour exclure ces lignes. Les mêmes valeurs en Arrow ordinaire restent des dates. Si vous convertissez les données vous-même, conservez les métadonnées des champs ou convertissez les dates en texte en SQL.

### PostgreSQL

Avec une `row_key`, le pilote conserve volontairement une transaction `REPEATABLE READ READ ONLY` dédiée par résultat direct vivant afin d’exporter un instantané MVCC (`pg_export_snapshot()`). Le comptage initial vérifie aussi l’unicité et l’absence de clés nulles. Chaque page et chaque curseur d’export importent ce même instantané via le pool de lecture afin de préserver la cohérence entre deux pages malgré des écritures concurrentes. Les pages successives repartent du dernier tuple de tri, avec la clé pour départager les égalités. Pour un saut sans repère, une requête avec `OFFSET` lit uniquement les clés de tri, puis la page est recherchée par valeur. Un index composite adapté aide ; un saut arbitraire n’est pas à coût constant.

Dimensionnez `max_connections` pour **une connexion d’instantané supplémentaire par résultat direct ouvert** en plus du pool de lecture (jusqu’à 8 connexions par DSN et par processus Python, multiplié par `PALIER_WORKERS` ou par les sessions actives sous `--isolate-sessions`). Bornez `result_ttl` (300 s par défaut) et privilégiez un **réplica de lecture** sur les bases OLTP très modifiées, car un instantané `REPEATABLE READ` retient l’horizon MVCC `xmin` et retarde `VACUUM`. Palier ferme explicitement la connexion d’instantané après expiration, remplacement ou fin de session, dès le départ du dernier lecteur. Annuler un export libère son lecteur, pas l’instantané encore utile à la grille. La transaction applique une limite locale `idle_in_transaction_session_timeout` (~`result_ttl + 5 s`, sans jamais desserrer un réglage plus strict de la base) si le serveur la prend en charge. Elle borne l’inactivité, pas le temps de calcul. Si la base ferme l’instantané plus tôt, les lectures suivantes échouent explicitement en résultat expiré (HTTP 410) au lieu de mélanger deux états. Sans clé stable, Palier fige le curseur dans un Parquet privé au lieu d’inventer une clé de pagination. En mode automatique, le planificateur estime le volume avant lecture ; un petit résultat qui déborde suit aussi ce chemin sur disque.

En mode `remote="auto"`, après une estimation `EXPLAIN` hors transaction explicite, un résultat estimé dans `max_local_bytes` reste lu via un curseur `REPEATABLE READ READ ONLY` et n’est matérialisé en Arrow local que si son IPC sérialisé tient aussi dans ce budget (sinon le même curseur bascule en Parquet privé). Les lectures simples matérialisées (`remote=False`) s’exécutent hors transaction en lecture seule. Aucun chemin PostgreSQL ne fixe de `command_timeout` côté client : utilisez un rôle de base en lecture seule et réglez `statement_timeout` côté serveur.

Le curseur PostgreSQL ne fournit pas toujours la précision et l’échelle de `NUMERIC`. Palier transporte alors les chiffres en texte avec leur type logique : le tri et les comparaisons restent décimaux dans la grille Arrow et dans le repli Parquet, sans conversion en flottant. Un identifiant texte comme `00123` reste du texte.

La recherche textuelle dépend de la collation de la base, notamment pour la casse des lettres accentuées. Une requête de KPI indépendante ne participe pas à cette transaction. Utilisez des projections déterministes : un instantané MVCC ne fige pas les générateurs aléatoires ni une source externe.

### BigQuery : contrat testé hors ligne

Pour une table nommée, Palier épingle `FOR SYSTEM_TIME AS OF` à une date commune aux requêtes issues du même `p.data(...)` lorsqu’une table distante est déclarée. `refresh()` renouvelle cette date. Désactivez ce comportement avec `snapshot="off"` si la source ne le supporte pas. Le SQL libre de `p.sql.query` n’est pas réécrit : précisez l’instantané dans la requête si nécessaire.

Avec une portée partageable et un `ttl` positif, les montages d’une même source dans le même worker réutilisent la date de référence pendant ce délai, dans la même portée d’accès. Les KPI identiques peuvent ainsi partager leur cache. Chaque grille conserve sa propre référence de session. Les sessions ouvertes ne changent pas de date quand une autre session actualise la source.

- La requête de base est exécutée une fois. Le pilote attend sa destination et mesure le résultat avec `num_bytes` **avant le transfert**. Les octets de la source scannée ne permettent pas de prédire la taille de la réponse. Le mode automatique ne garantit donc pas un coût BigQuery maximal.
- Avec `d.sort("rang").select("id", "libelle")`, la destination conserve en privé la clé de tri nécessaire aux recherches ultérieures. Seules les colonnes projetées sont affichées, recherchées et exportées.
- Les pages demandent un intervalle au job terminé (`jobs.getQueryResults`). L’export lit sa destination, en un flux Storage Read Arrow si disponible avec `palier[bigquery-storage]`, sinon par REST (`read_api="rest"` le force). Une lecture Storage partielle n’est jamais reprise en REST au risque de dupliquer des lignes.
- Un nouveau tri ou filtre de grille peut lancer un **nouveau job** sur la destination, pas sur la table métier. Les deux variantes les plus récentes sont réutilisées. `maximum_bytes_billed` est absent par défaut et transmis à chaque job lorsqu’il est réglé. Ce n’est ni un budget cumulé ni une promesse de gratuité. La disparition d’une destination ne déclenche pas une relecture de la source.
- Les tests utilisent le SDK avec un transport local simulé et des lots synthétiques DATE, NUMERIC, BIGNUMERIC et STRUCT. Les droits, les contraintes d’accès aux destinations anonymes, les coûts, l’ordre physique des flux et l’annulation sur le service GCP n’ont **pas** été validés en production.

Avec `--inspect`, le prochain bilan d’exécution distingue chargements, recherches, tris, recherches avec tri et réutilisations. Dans la session, un même job identifié par projet, région et identifiant ne compte qu’une fois. Relire une page ou exporter une destination ne crée pas de coût de requête supplémentaire dans ce bilan. Les slot-heures sont la somme des `slot_millis` connus divisée par 3 600 000. Comme pour les octets traités et facturés, une mesure manquante est signalée et rend le total partiel ou indisponible. Ce diagnostic ne remplace pas un relevé de facturation.

## Sélection, débit et fichiers

Sur une page comme à l’export, `q` cherche du texte dans les colonnes publiques. Le filtre HTTP `filter=0:>=200` compare la première colonne numériquement ; `filter=2:=00123` demande une égalité sur la troisième colonne et conserve les zéros initiaux d’un texte. Sans opérateur, le filtre cherche une sous-chaîne. Les comparaisons d’ordre sur les colonnes non numériques sont refusées (HTTP 400), pas remplacées par une recherche littérale. Ces paramètres ne modifient pas les prédicats du jeu de données.

Sans `row_key`, la table est en lecture seule. La clé doit être entière ou textuelle, unique et non nulle. En mode distant, le worker valide la version et les positions servies. Il conserve les clés de 16 384 positions et celles déjà sélectionnées. La limite est de **256 clés explicites**, sans « Tout sélectionner ». Un doublon, une position inconnue, une version périmée ou un dépassement invalide toute la modification.

Rust demande les pages et les lots au worker, hors du thread du graphe. Un flux ne reçoit qu’un crédit à la fois : la consommation du corps HTTP autorise le lot suivant (`export_next`). Chaque crédit porte l’identifiant du flux, la séquence et la limite de trame. Une coupure HTTP envoie `export_cancel`. La lecture active est interrompue selon les capacités du pilote ; aucune autre tranche n’est demandée. Huit places sont réservées aux pages et quatre aux exports distants, avec au plus **deux exports par session** (HTTP 429 au-delà). Si le transport HTTP ne réclame plus de bloc pendant 30 secondes (`PALIER_EXPORT_IDLE_MS=30000`), le serveur interrompt le flux et rend la place. Ce délai commence après la livraison d’un bloc au transport, pas pendant le calcul du lot suivant. La jauge `active_remote_exports` de `/metrics` indique le nombre de places occupées. Les exports de tables locales matérialisées n’utilisent pas ces places (activez `PALIER_RATE_LIMIT_RPS` et les limites du proxy inverse si nécessaire).

Une page fournit au plus 500 lignes. La cible `target_batch_bytes` des trames d’export vaut 1 Mio par défaut, en comptant l’enveloppe Arrow. Une ligne indivisible peut dépasser la cible ; la limite absolue reste 2 Mio. Une page ou une ligne individuelle trop large est refusée, jamais tronquée. Le lot source du pilote et ses buffers peuvent être plus grands qu’une trame.

Le paramètre HTTP historique `filter=` réserve les séparateurs `,` et `;;` ; utilisez une condition SQL paramétrée pour ces valeurs littérales. Le CSV couvre la projection complète et conserve le texte brut, y compris un préfixe `=`. Pour des textes non fiables, importez le CSV en colonnes texte ou préférez le XLSX typé. Le XLSX utilise une seule feuille et un flux ZIP64 : **1 048 575 lignes de données** plus l’en-tête, 16 384 colonnes et 32 767 unités UTF-16 par cellule. Au-delà du nombre de lignes, la grille masque le lien Excel et le bouton XLSX propose explicitement le CSV. Le serveur ne change pas de format à l’insu de l’appelant. Pour les types imbriqués ou binaires, choisissez le CSV ou projetez le texte en SQL. Pour BigQuery, les textes sont vérifiés lot par lot sans rescan : une cellule incompatible tardive interrompt le téléchargement.
