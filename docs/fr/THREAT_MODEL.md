# Exécution et limites de confiance de Palier 1.0

[English](../THREAT_MODEL.md) · [Accueil](README.md)

## Application

Un script Palier est un programme Python exécuté avec les droits du processus. Ce n’est pas un bac à sable. Le montage, le rechargement et l’export HTML peuvent lire des fichiers, charger des dépendances ou appeler des services. Les modules importés peuvent être partagés entre les sessions d’un worker. Déclarez les états de session dans le script monté plutôt que dans les variables globales d’un module importé.

Utilisez `--isolate-sessions` pour séparer les interpréteurs. Un délai positif `--run-timeout` active aussi cette isolation par défaut. `--cancel-grace-ms` règle le délai avant arrêt d’un interpréteur isolé bloqué. Une interruption ne garantit ni l’annulation d’une opération distante ni le retour à l’état précédent. Un processus tué peut perdre sa session.

Les [erreurs applicatives](ERRORS.md) portent une référence publique. Limitez l’accès au journal du service. Avec `--inspect`, les traces peuvent inclure des données applicatives.

## Utilisateurs et données

- Le serveur écoute par défaut sur `127.0.0.1:8600`. L’inspecteur `--inspect` est réservé à la boucle locale.
- `PALIER_AUTH_MODE=none` ne distingue pas les utilisateurs. Les modes `headers` et `jwt` peuplent `ctx.user` dans les lectures et commandes. Hors boucle locale, le mode `headers` exige une configuration de proxy de confiance (`PALIER_TRUSTED_PROXIES` ou `PALIER_PROXY_SECRET`). Le mode `jwt` accepte HS256 ou RS256, pas les deux simultanément.
- L’application et la source sont responsables des autorisations, y compris pour les lignes d’une table et les exports. Un filtre visuel n’est pas un contrôle d’accès. Une liste d’autorisations Python vide filtre toutes les lignes ; une sélection analytique vide peut signifier « tout ».
- Un fichier Parquet local est lu avec les droits du processus. Les buffers d’une même révision et d’un même plan de lignes peuvent être communs aux utilisateurs d’un worker. Les valeurs des prédicats font partie de la clé, pas l’identité de l’utilisateur. Appliquez les droits dans la source ou le plan avant de publier une table. Pour isoler les interpréteurs, utilisez `--isolate-sessions`.
- Par défaut, les requêtes ont la portée `session`. Pour des données privées partagées entre sessions d’une même identité, utilisez `scope="user"` et vérifiez le périmètre côté source. Réservez `scope="global"` aux résultats publics. Le cache et les lectures mutualisées sont locaux au worker. Ne partagez pas une clé explicite entre sources ou périmètres différents.
- Les résultats SQL paginés appartiennent à une session. Un résultat déjà ouvert reste lisible par son export en cours après son retrait de la grille. Une modification des droits ne révoque pas rétroactivement les octets transmis ni les instantanés déjà ouverts. Limitez leur durée de vie et le stockage temporaire ; voir le [contrat des tables distantes](REMOTE_TABLES.md).
- Un export HTML contient les données intégrées au document. Il démarre une session anonyme et ne reprend pas les droits de l’onglet ouvert.
- Avec `p.chat_store`, les visiteurs anonymes partagent le même historique local. Pour isoler les fils par utilisateur, configurez l’authentification. Un reçu historique ne permet pas de confirmer une action. Si le résultat reste inconnu, vérifiez l’opération dans le système métier avant de la répéter. Voir le [guide du chat](CHAT.md).

## Interactions

Un événement associe une génération, une révision de vue et un identifiant d’intention. Le navigateur peut regrouper des modifications de contrôles rejouables, jamais redater une commande en attente. Le serveur vérifie la révision avant de préparer les arguments. Ces vérifications empêchent le rejeu ordinaire d’un clic sur une autre vue ; elles ne rendent pas une écriture distribuée transactionnelle.

Validez l’identité, les arguments et les invariants métier dans la commande. Pour rendre une écriture idempotente, enregistrez son identifiant d’intention et la mutation dans la même transaction, comme dans [l’exemple de réservation](../../examples/reactive/reservations.py).

À [l’arrêt](OPERATIONS.md#arrêter-et-mettre-à-jour), Palier laisse aux commandes admises un délai pour finir, sans les rejouer. Un worker peut signaler la fin du traitement même si la commande a échoué. Ni ce signal ni une sortie normale ne prouvent qu’un système distant a validé l’écriture. Si l’issue est inconnue, vérifiez les enregistrements de l’application avant d’autoriser une nouvelle tentative.

## Déploiement HTTP

- `PALIER_BASE_PATH=/mon-app/` expose la page, les fichiers statiques, le WebSocket et les routes HTTP sous ce préfixe. Le proxy doit transmettre le préfixe et les mises à niveau WebSocket. Vérifiez la disponibilité sur `/mon-app/health`.
- Par défaut, le navigateur ne peut pas afficher l’application dans une iframe. Pour autoriser des parents précis, définissez par exemple `PALIER_FRAME_ANCESTORS="https://portal.example.org 'self'"`. Ce réglage CSP n’authentifie personne.
- Sans `PALIER_METRICS_TOKEN`, la route `/metrics` n’accepte que les connexions directes de boucle locale sans en-têtes de transfert d’adresse. Un proxy local qui efface ces en-têtes ressemble à une connexion locale : bloquez cette route sur le proxy ou configurez le jeton. Lorsqu’il est défini, il est obligatoire même en local (`Authorization: Bearer …`).
- Pour `PALIER_AUTH_MODE=jwt`, choisissez **une** source de vérification : `PALIER_JWT_SECRET` (HS256) ou `PALIER_JWKS_FILE` (fichier JWKS de clés publiques RSA pour RS256). Le serveur lit ce fichier local au démarrage ; pour renouveler les clés, publiez les anciennes et les nouvelles pendant la transition, puis redémarrez. Aucune URL de clé issue du jeton n’est consultée. RS256 exige un `kid` connu et une expiration. Définissez `PALIER_JWT_ISSUER` et `PALIER_JWT_AUDIENCE` pour contraindre l’émetteur et le destinataire attendus. L’accès HTTP à une session authentifiée doit conserver son identité et ses rôles.

## État et contenu applicatif

Après une fermeture anormale du WebSocket, le navigateur peut interroger `GET /session-check` pour savoir si l’ancienne session appartient à un autre utilisateur. Transmettez cette requête avec la même authentification et le même préfixe que le WebSocket, sans redirection ni cache. Masquez `X-Palier-Session` dans les journaux du proxy. Seul un conflit de propriétaire explicite efface l’ancien identifiant de session, pas une simple coupure réseau. Ce contrôle ne donne aucun accès à la session.

- Les paramètres `url=` sont publics dans l’adresse, l’historique et potentiellement les journaux. Ne les utilisez ni pour des secrets ni pour attribuer des droits. Les contrôles compatibles et les valeurs simples modifiées de p.state (y compris dans les vues) peuvent être conservés en mémoire pour la reprise du worker, dans une enveloppe JSON de 64 Kio par session. N’y stockez pas de secrets. `PALIER_WORKER_CHECKPOINT=0` désactive cette reprise. Les commandes, formulaires, fichiers et sélections de table ne sont pas rejoués.
- Le rejeu navigateur des contrôles modifiés dans `sessionStorage` est conditionné à un repère opaque HMAC-SHA256 (`replay_context`) transmis dans `hello`, liant le mode d’authentification effectif, `base_path`, l’émetteur et le destinataire JWT le cas échéant, l’identifiant effectif et les rôles triés uniques sans exposer d’identité brute. Si `replay_context` est absent, invalide ou différent (autre compte, changement de rôle, changement de mode ou continuité non prouvée), le client purge le cache local, les saisies en attente (`unsent`), les brouillons de formulaires, les éléments déjà affichés et le focus avant d’afficher la vue suivante. La reprise après redémarrage complet est conservée en mode local sans authentification, ou avec un secret stable d’au moins 32 octets en HS256 (`PALIER_JWT_SECRET`) ou en mode en-têtes (`PALIER_PROXY_SECRET`). Utilisez des secrets aléatoires indépendants : la longueur seule ne suffit pas. Dans les autres cas, notamment RS256/JWKS et les secrets courts, la clé est éphémère et la saisie n’est pas restaurée après un redémarrage. Un visiteur non identifié en mode en-têtes ne bénéficie pas du rejeu. Les préférences d’affichage stockées dans `localStorage` (thème, volet latéral, colonnes masquées opt-in) ne contiennent ni saisie ni filtre.
- Seul un contrôle `p.upload` actif, identifié dans la session, permet l’envoi d’un fichier. Limite par défaut : 10 Mio, réglable jusqu’à 100 Mio, sous réserve des budgets du serveur. Le nom, le type MIME et le contenu restent des entrées non fiables. Validez-les avant usage et ne construisez pas de chemin à partir du nom envoyé.
- `p.component` exécute un module local de confiance dans l’origine de l’application. Ne chargez jamais un fichier utilisateur comme module. Les événements renvoyés par un composant doivent être validés par le code métier. Les [résultats distants](REMOTE_TABLES.md) et les répertoires temporaires doivent être protégés comme les données sources.
