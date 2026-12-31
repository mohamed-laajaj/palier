# ADR — Chat natif : conversation, vue et intention

[English](../CHAT_ARCHITECTURE.md) · [Accueil](README.md)

**Accepté le 31 décembre 2026 · protocole interne v1 · Lots 0 à 5.** Toute modification des
invariants ci-dessous requiert une nouvelle décision et une preuve de non-régression.
Les trames internes ne font pas partie de l’API Python.

Le [guide du chat](CHAT.md) décrit le contrat public : conversation, blocs
analytiques, progression, citations, propositions d’actions métier, historique
et adaptateurs facultatifs.

## Décision

Le réactif gère ce qui change. La conversation conserve ce qui s'est passé.
Les commandes contrôlent ce qui peut s'exécuter. Pas de nouveau serveur, de SDK
IA obligatoire, d'agent intégré ou de code généré exécuté par Palier.

Un tour est une intention explicite, jamais une dépendance réactive, une entrée de
cache ou un lecteur redémarrable. Une seule génération active par conversation.
Le service Python de session est propriétaire de l'historique et des montages ;
le worker asynchrone ne manipule ni DOM ni graphe. Rust détient une projection
bornée pour les navigateurs de la session authentifiée, pas la mémoire du modèle.

## Deux horloges, une connexion

- `generation/revision` : garder les transactions atomiques de vue. Envoi,
  régénération, effacement, sélections et approbations restent soumis à la vue
  affichée et à son identifiant d'intention. Ne jamais les réestampiller.
- `conversation/seq` : numéro strictement croissant, attribué par un seul
  ordonnanceur pour tous les événements, y compris les réservations. Un tour
  logique a un identifiant stable ; chaque tentative a son propre `run`.
  Un effacement change de conversation. Un paquet d'une ancienne tentative ne
  peut jamais compléter la suivante.
- Transport sur le WebSocket existant, lecteur indépendant de l'écrivain. Canal
  borné séparé des transactions de vue. Pas de `run`, de checkpoint ni de
  remplacement de la réponse entière pour un fragment. Regrouper les fragments
  (cible 40 ms, seuil en octets, vidage avant réservation et fin). Ne jamais
  utiliser la boîte « dernier résultat » de `@p.stream` pour des deltas.
- `chat_start → (chat_delta | chat_block_reserve | chat_proposal | chat_status | chat_source)* → chat_end`.
  Un `chat_freeze` ou un `chat_decision` peut aussi cibler un tour antérieur.
  Un bloc réservé a un identifiant et un curseur. Son sous-arbre réactif est
  publié dans une transaction ordinaire, éventuellement commune à plusieurs
  blocs. S'il arrive avant la réservation, il reste détaché. Sinon, sa place
  est réservée entre les textes. Une erreur de bloc reste locale. La fin de
  génération n'implique pas que tous les montages soient terminés.
- Snapshot de vue et projection chat distincts. Un client ignore les doublons
  et demande `chat_resync` sur un trou. Une perte sur le canal chat ne doit
  jamais provoquer un rejeu du dashboard. Rust renvoie un état consolidé avec
  curseur, sans solliciter Python. Pas d'objectif de latence sans mesure.
- `chat_stop` hors révision, limité au run actif de la conversation de la
  session attachée. Idempotent, prioritaire, sans pause générale ni timer de
  destruction du processus isolé. L'annulation d'un SDK bloquant est coopérative :
  arrêt de publication garanti, pas de promesse de fin de facturation distante.

### Contrat de fil retenu pour la preuve

Notations du transport, non contractuelles pour le développeur d'une app :

| Sens | Trame | Condition |
|---|---|---|
| Navigateur → session | Valeur de contrôle `{action, conversation, text? ou run?}` | Enveloppe habituelle `__palier_event__` ; actions `send`, `regenerate`, `clear` |
| Navigateur → session | `{action: "confirm" ou "reject", conversation, run, proposal_id}` | Même enveloppe, révision capturée au clic, aucun champ supplémentaire |
| Navigateur → session | `new`, `open(thread)`, `rename(thread,title)`, `delete(thread)`, `search(query,page?)`, `branch(thread,run)`, `older`, `newer` | Seulement avec stockage. Même enveloppe, `conversation` montée et champs exacts. L’identité de l’utilisateur ne fait jamais partie de la demande. |
| Navigateur → Rust | `{op: "chat_stop", conversation, run}` | Seul le socket attaché détermine la session ; un Stop périmé est sans effet |
| Navigateur → Rust | `{op: "chat_resync"}` | Un seul rattrapage en attente par socket ; aucun événement de vue |
| Python → Rust | `{op: "chat", sid, params: événement}` | Événement séquencé par conversation ; `chat_clear` retire l'identité entière |
| Événement | `chat_restore {conversation, seq, run, record}` | Suite initiale de tours ordonnés uniquement ; vérification des budgets, des références et des états, puis rediffusion du seul enregistrement public validé. |
| Événement | `chat_status {conversation, seq, run, message}` | Uniquement pendant le run actif. Remplace `progress` dans la projection ; fin, interruption et erreur l’effacent. |
| Événement | `chat_proposal {conversation, seq, run, proposal_id, label, title, detail, tone, status}` | Une entrée ordonnée dans `parts`, ni clé métier ni arguments. |
| Événement | `chat_decision {conversation, seq, run, proposal_id, status}` | Remplacement du seul état de la carte, même après `chat_end`. |
| Événement | `chat_source {conversation, seq, run, label, detail, url}` | Ajout ordonné à `sources`, distinct de `parts`. Conservé à la fin, remplacé sur régénération. |
| Rust → navigateur | Événement ou `{op: "chat_snapshot", chats}` | Sous le même verrou, couper la projection et abonner le client à la suite |
| Vue → emplacement | `set(kind="chat_slot", props={conversation, block, after_seq})` | `after_seq` désigne la réservation ; le montage ne dépend pas de l'ordre d'arrivée des canaux |

Limites : quatre projections de chat par session, seize tours par fenêtre,
128 Kio de texte par réponse, huit blocs et 8 Mio d'arguments cumulés par réponse.
Cinq blocs interactifs ou 16 Mio d'arguments vivants par session, au premier seuil
atteint. Les octets des arguments ne mesurent pas la mémoire totale du processus
ou les allocations internes d'un rendu Python. Canal Rust de 64 événements ;
le dépassement fait reprendre depuis la projection, sans rejouer le fournisseur.

Le producteur coalesce l’avancement non lu sous verrou. Les citations, elles,
ne sont pas écrasées. Python et Rust vérifient les limites UTF-8 : 512 octets
d’avancement, huit citations (256 pour le libellé, 1 024 pour le détail, 2 048
pour l’URL HTTP(S) absolue sans identifiants). Un événement invalide n’avance
pas le curseur. Ni ces annotations ni le texte ne provoquent de commit de vue.
La même fonction DOM rend les citations du chat et de la copie HTML, sans
interpréter le Markdown et sans charger de ressource.

## Contexte et cycle de vie

- Accepter la question une fois. Le brouillon et les pièces jointes restent
  disponibles jusqu'à acceptation. Si le contexte est indisponible, désactiver
  l'envoi et revalider à l'admission. Ne pas attendre un futur filtre arbitraire.
  Capturer des valeurs bornées par copie, pas un plan ou un signal vivant.
- Historique modèle immuable, incluant la question courante une fois. Un arrêt
  volontaire après du texte garde la paire marquée interrompue ; un arrêt à
  vide ou une erreur excluent la paire par défaut. Jamais de fragment d'appel
  d'outil. Statut, texte, résumé de bloc et événements métier sont distincts.
- Navigation ou perte de socket : détacher la vue, pas le tour accepté.
  Même clé dans la même session : retrouver la conversation, sans conserver
  l'Owner démonté. Stop, délai dédié, fermeture ou effacement arrêtent le run.
  Après perte de l'interpréteur, aucune relance automatique. Ni conversation ni
  contrôle interne aux blocs dans le checkpoint des filtres (64 Kio).
- Régénérer seulement le dernier tour, avec sa capture originale, un nouveau
  run et sans réexécuter ses actions. Une analyse du contexte actuel est un
  nouvel envoi. Les suggestions et boutons suivent la même admission.

## Vues et rétention

Un bloc est un sous-arbre isolé, monté sur le thread de session dans un tour
réactif ouvert. Ses descendants partagent son espace de clés. Lecture, observation,
liaison, peek et écriture ne traversent pas la frontière vers le dashboard ;
une commande asynchrone n'hérite pas des requêtes externes. Le code Python de
l'application reste de confiance : ce contrat n'est pas une sandbox.

Le gestionnaire transmet les arguments nommés par copie typée (8 Kio par bloc)
ou par instantané Arrow IPC immuable : `turn.snapshot` lie la copie à la tentative,
`turn.block` la transmet au seul emplacement qui la consomme via `p.data`.
Ni chemin réactif, ni LazyFrame, ni entrepôt vivant, même pour une table ou un
graphique qui accepterait ces entrées hors chat. Groupes de zoom, contrôles et
onglets restent locaux à l’instance. Les données Arrow ne vont jamais dans
`turn.messages` ; le résumé explicite (2 Kio) va dans `summaries`, pas dans
`content`. Seul un rendu enregistré par l'application peut créer un bloc ;
le texte d'un modèle n'est jamais une instruction d'interface.

Limiter les octets, le nombre de conversations, de tours et de blocs. Libérer
les abonnements, contrôles, handles et tables des blocs évincés. Un bloc figé
conserve une représentation inerte (résumé ou indication d'expiration).
Une archive durable ne contient que le résumé du bloc. Ne jamais reconstruire silencieusement
un ancien chiffre à partir d'une source actuelle.

## Actions

Le fournisseur retourne ou émet un `ChatProposal` sans suspendre de coroutine.
`turn.propose` vérifie la session, la durée de vie de la commande hors îlot,
la liaison des paramètres (y compris `ctx`) et les valeurs typées gelées (8 Kio).
L’aperçu est du texte simple : titre et libellé de 256 octets chacun, détail
de 2 048 octets, au plus 12 paires de 128/512 octets. Seuls cet aperçu et l’état
partent avec l’identité de carte. Rust vérifie les champs avant diffusion.

Le thread de session est le seul auteur du journal. L’identité est le couple
(tour logique, clé explicite de 128 octets ou rang numérique). L’UUID serveur
`proposal_id` identifie le reçu, **pas** le clic. Le navigateur envoie une nouvelle
intention via `captureIntent()`. Le worker vérifie génération et révision, puis la
session contrôle l’intention, la conversation, le run terminé, la cible toujours
montée et sa disponibilité. Une décision ne transporte jamais d’arguments.

- `proposed → rejected | expired | running`. L’admission au lancement est
  atomique, avant l’appel à la commande ou sa soumission asynchrone. Les
  arguments et la référence à la commande quittent le reçu dès cette transition.
- `running → done | failed | unknown`. Le résultat de la commande est provisoire
  jusqu’à la fin du lot réactif, invalidations incluses. Une issue incertaine
  n’est jamais rejouée. Une défaillance fatale conserve une vue en lecture seule.
  L’application vérifie droits et préconditions et protège l’écriture par
  `ctx.intent_id = proposal_id` dans sa transaction.
- Au démontage, à l’arrêt du flux ou au remplacement du tour, seules les cartes
  non décidées expirent. Une régénération peut déplacer les reçus sans changer
  l’aperçu d’origine. Un reçu omis est réinséré avant `chat_end`. La projection
  Rust admet aussi qu’une commande finisse pendant la régénération.
- Effacer retire la projection, sans annuler les écritures. Une fin tardive
  complète le journal sans être publiée dans le nouveau fil. Limites : huit
  identités par tour et 1 024 par session, sans éviction de reçu pour réarmer
  une proposition. Le contexte modèle ne reçoit que le tuple
  immuable `actions` (libellé, clé, état), jamais l’aperçu ni des données privées.

## Historique durable et branches

**Deux identités distinctes.** `thread` identifie une ligne durable ; une
`conversation` est une projection éphémère. Le navigateur ne choisit ni la
session ni le périmètre de stockage. La session sérialise sans ambiguïté le
triplet (type de principal, identifiant authentifié, clé du widget). Le mode
`none` dispose d’un espace local partagé et distinct de tout utilisateur
authentifié. En mode authentifié, refuser une identité absente. La lecture
d’un identifiant étranger et celle d’un identifiant inconnu échouent de même.

**Bascule.** Geler les blocs, retirer les jetons d’envoi de fichiers, publier
`chat_clear` pour l’ancienne projection puis attribuer une identité neuve et
repartir de `seq=1`. Une génération masquée reste attachée à son propre objet
Python ; elle n’émet plus de trames. Réassocier son jeton Stop sous verrou au
retour. Au plus quatre fils masqués par session ; évincer le moins récemment
consulté parmi les inactifs, jamais une génération en cours. Refuser une
bascule qui dépasserait ce budget. L’index de la vue ne contient que
24 métadonnées par page. Pas de cache Rust de toutes les archives.

**Écritures.** Le contrat [ChatStore](CHAT.md#brancher-son-propre-stockage)
est optionnel. SQLite utilise WAL, des lectures courtes et `BEGIN IMMEDIATE`
pour les transactions d’écriture. Les requêtes lient le périmètre sur les
trois tables, y compris les jointures du journal. Recherche par sous-chaîne
littérale après `casefold`, sans interpréteur de requêtes. Enregistrer le tour
avant de lancer le fournisseur et les lots de fragments avant leur publication.
Comparer la version du fil à chaque écriture. Si elle a changé, ne pas
écraser le travail concurrent : signaler le conflit et imposer la réouverture.
La progression éphémère ne provoque aucune écriture. Si le stockage refuse
le lot courant, y compris au dernier fragment, retirer ses montages, ses
réservations de reçus et son contenu avant de restaurer la séquence. Seules
les cartes déjà publiées peuvent émettre une expiration avant la fin en échec.
Sur une archive en lecture seule, conserver l’export, pas les actions de gestion.

**Reprise.** Une reconnexion à la session vivante retrouve son exécution.
Un chargement durable ne donne en revanche aucun droit d’exécuter quoi que
ce soit. Projeter `running → interrupted` pour un tour, `running → unknown`
et `proposed → expired` pour ses actions. Ne pas modifier par simple lecture
l’état de comparaison d’un autre worker potentiellement actif. Un ancien
tour partiel reste partiel ; aucune requête, capture ou commande n’est
reconstruite. Seul un tour encore vivant avec sa capture peut être régénéré.
Rust refuse notamment un tour historique actif, une carte historique armée,
un bloc non figé et toute trame de restauration tardive.

**Branches, pas de fusion.** Copier en transaction le préfixe jusqu’au
`run` choisi inclus. Le lien parent est informatif ; la branche n’a pas
besoin du parent pour être lue. La suite est linéaire et indépendante,
sans les tours postérieurs du parent. Une régénération remplace la tentative
du dernier tour, pas les préfixes déjà branchés. Les parties de carte ne
stockent que la référence au reçu, jamais une nouvelle intention. Le journal
`chat_actions` n’a pas de suppression en cascade. Les transitions sont
conditionnelles, y compris la prise de `running` avant tout appel. En cas
d’échec du stockage, ne pas lancer l’écriture ; si le résultat n’a pas pu
être confirmé, afficher `unknown`. La transaction métier reste à la charge
de l’application.

L’archive est construite par liste blanche : texte, noms de fichiers, résumés,
sources, aperçus et états. Aucun octet de fichier ou d’Arrow, contexte capturé,
argument privé, code du gestionnaire ou jeton d’intention du navigateur.
L’export de conversation utilise seulement les tours affichés ; l’export
statique d’application n’ouvre pas le stockage.

## Frontière des adaptateurs

Le sous-module explicite `palier.chat_adapters` ne dépend d’aucun SDK, client
HTTP ou protocole d’agent installé. Il ne choisit pas de modèle, n’accède à
aucune clé et n’ouvre aucune connexion. Les applications fournissent les flux.
Le serveur, les contrôles et les types du module racine ne changent pas.

1. **Sortie du contexte.** Construire par liste blanche un nouvel historique
   OpenAI, Anthropic ou Gemini. La question courante est déjà incluse. Séparer
   l’instruction système fournie par l’application du contexte utilisateur
   explicite (texte ou JSON fini, 8 Kio après conversion). Projeter les dates
   en ISO 8601, les décimaux finis en texte à virgule fixe et les sélections
   en `keys` et `empty` uniquement. Annoter l’interruption. Résumés et
   décisions sont optionnels ; un reçu ne projette que `label, key, status`.
   Pas de sérialisation générique de tableau, fichier, capture, source, argument,
   identifiant de commande ou résultat privé.
2. **Lecture.** Vérifier Stop avant et après lecture et fermer les itérateurs,
   flux ou gestionnaires de contexte, même en cas d’erreur. Le flux synchrone
   reste coopératif. Ne publier que les deltas de texte, jamais un instantané
   complet ni des arguments d’outils partiels. Le lecteur SSE borne chaque
   enveloppe à 262 144 octets UTF-8 par défaut, normalise les fins de ligne et
   ne livre pas un événement incomplet après annulation.
3. **Entrée AG-UI.** Traduire le texte et les étapes (statut éphémère d’une
   ligne, 512 octets). Ignorer les instructions d’état, les messages
   historiques externes et les données brutes. Ni HTML exécutable ni accès
   direct aux composants, aux commandes ou au journal. Un outil et un événement
   personnalisé ont chacun leur liste d’autorisation, vide par défaut. Ne
   jamais résoudre un nom par import, attribut dynamique de l’application ou
   évaluation de code.
4. **Appels.** Au plus 16 appels par réponse et 65 536 octets d’arguments
   par appel par défaut. Un identifiant ne peut être commencé qu’une fois.
   Assembler séparément les fragments entrelacés. N’invoquer le gestionnaire
   autorisé qu’à la fin, sur un objet JSON fini sans clés dupliquées.
   Seul un tampon de zéro octet vaut implicitement `{}`.
   Refuser les appels inconnus, incomplets, hors ordre ou hors budget. Une
   erreur distante devient une erreur locale générique, pas une trace brute.
   Seul le code applicatif valide le schéma et les droits, crée les blocs et
   propose les commandes. Une proposition reste soumise à toutes les règles
   d’admission, de confirmation et de persistance des lots précédents.

## Périmètre et preuves

Lot 0 : fondations, fournisseur déterministe local, rendu témoin en texte brut,
sans requêtes réseau automatiques du contenu. Ni compte cloud, ni clé, ni ajout
à la façade publique. Lot 1 : zone de saisie, Markdown incrémental sans images
externes, pièces jointes, adaptateurs synchrones et export statique. Lot 2 :
API analytique publique. Lot 3 : cartes de proposition et validation métier.
Lot 4 : stockage durable, branches et reprises. Lot 5 : connecteurs optionnels.

| Preuve du Lot 0 | Critère |
|---|---|
| 1. 10 000 fragments | Contenu exact, aucun commit de vue par fragment |
| 2. 100 interactions | Pas de refus imputable au flux |
| 3. Texte / bloc / texte | Ordre stable même si le montage arrive d'abord |
| 4. Reconnexion | Un seul appel fournisseur |
| 5. Client lent | Tampons bornés, reprise chat seule, aucun doublon |
| 6. Stop isolé | Aucun redémarrage ni perte de l'état du dashboard |
| 7. Deux clés identiques | Deux blocs indépendants |
| 8. Filtre parent | Aucun glissement historique, y compris via accès indirect |
| 9. 100 montages et démontages | Retour aux budgets de nœuds, abonnements et données |
| 10. Régénération après commande | Une seule exécution et trace préservée |

### Rejouer les preuves

Depuis la racine du dépôt, environnement de développement activé. Les fournisseurs
des tests sont locaux et déterministes. Les tests de transport utilisent le vrai
binaire et des sockets de boucle locale. Il faut le reconstruire **avant** pytest :
sans le binaire, les tests de transport sont ignorés.

```sh
cargo test --locked --manifest-path server/Cargo.toml
cargo build --release --manifest-path server/Cargo.toml
python -m pytest -q tests/test_chat*.py
node tests/test_native_views.mjs
python -m tools.native.browser --cases chat chat_analytics chat_actions chat_history chat_ecosystem --repeats 1 --report server/target/chat-browser.json
```

Le dernier contrôle nécessite Playwright, Chromium et WebKit. Il vérifie le
montage interactif, le rechargement, la stabilité du focus au gel d’un bloc,
le rendu inerte des images Markdown et l’arrêt. Il couvre aussi l’envoi refusé
après un changement de filtre pendant le transfert, la régénération avec la
capture d’origine et l’export HTML. Le test Node force les deux ordres
d'arrivée du bloc et de sa réservation, indépendamment du hasard du réseau.

Le scénario `chat_analytics` lance la vraie démo locale. Il contrôle le statut
temporaire, clique sur North, vérifie les deux commandes dans le XML du XLSX, puis
change le mois du dashboard et recharge la page. La réponse conserve son filtre
et sa source de mars ; la conversation HTML contient le résumé et la provenance,
pas les lignes, le statut temporaire ou un script.

Le scénario `chat_actions` confirme le filtre, refuse puis confirme une annulation
sur deux tours distincts, régénère après les décisions et recharge la page.
Le reçu demeure unique, l’export est inerte et ne contient aucun identifiant.
Les tests WebSocket refusent les bases périmées, les arguments injectés et les
doubles confirmations. Ils vérifient la reprise pendant une commande asynchrone,
avec et sans isolation du worker.

Le scénario `chat_history` lance deux analyses simultanées, retrouve un fil
par recherche, le renomme, branche une réponse, vérifie le contexte et l’export
de la branche puis redémarre serveur et navigateur sur le même fichier SQLite.
Il supprime le parent et rouvre la branche sur écran étroit. Les tests de
transport couvrent deux utilisateurs en modes en-têtes et JWT, les identifiants
forgés et le redémarrage sur une copie SQLite prise pendant une commande et
une réponse réelles. Les tests Python vérifient en plus les plafonds, les
écritures concurrentes et l’absence de données privées dans la base.

Le scénario `chat_ecosystem` utilise le producteur SSE local de la démo :
changer l’entrepôt pendant le calcul ne modifie pas le bloc, le clic sur
North filtre le XLSX, le suivi change seulement après confirmation et un
outil non enregistré ne crée aucune carte. Les tests d’adaptateurs exercent
les deux modes d’itération, un vrai serveur HTTP de boucle locale, le refus
des fragments malformés et la fermeture du transport au clic sur Arrêter.
Ils n’utilisent ni clé ni appels aux fournisseurs.
