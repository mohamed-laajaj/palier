# Chat natif

[English](../CHAT.md) · [Accueil](README.md)

Pour suivre les exemples en français, placez `locale = "fr"` dans la section `[ui]` de `palier.toml` à côté des scripts. Les clés et les données de démonstration restent en anglais.

Par défaut, une conversation vit le temps de la session. Avec `store=`, vous
pouvez la retrouver après un redémarrage. Palier fournit la saisie, le transport,
le rendu et l’historique ; votre fonction produit la réponse. Aucune clé ni
bibliothèque de modèle n’est nécessaire pour commencer.

```python
import palier as p

assistant = p.chat("Assistant", suggestions=["Bonjour !"])

@assistant.on_message
def repondre(turn: p.ChatTurn):
    return f"Vous avez écrit : {turn.text}"
```

Enregistrez le script et lancez `palier run app.py`. Pour essayer un flux avec deux
contrôles et des fichiers, lancez `palier run examples/reactive/chat.py`. Les
montants de cette démo sont fictifs et calculés localement.

Pour essayer une réponse interactive avec l’option `palier[data]` :

```sh
palier run examples/reactive/chat_analytics.py
```

En mars, demandez **Quelle région arrive en tête ?** puis cliquez sur la barre
**North**. La réponse passe de six à deux commandes, pour **5 600 €**. Le bouton
**Exporter les lignes** produit un XLSX contenant M01 et M04. Le dashboard
reste à **12 400 €**. Passez ensuite à février : la réponse de mars reste
consultable et filtrable. La démo utilise un registre fictif en mémoire.

Pour essayer les décisions métier, lancez
`palier run examples/reactive/chat_actions.py`. Choisissez **Examiner le dossier
AT-104**, appliquez le filtre **North**, puis refusez l’annulation. Le compteur
indique **22** places réservées. **Régénérer** conserve les deux décisions.
Envoyez une nouvelle question et appliquez cette fois l’annulation : il reste
**20** places réservées et une seule annulation. Aucun service externe n’est
contacté. [Voir le contrat des actions](#proposer-une-action).

## Conserver et brancher des conversations

```python
from pathlib import Path
import palier as p

historique = p.chat_store(Path(__file__).with_suffix(".palier.sqlite3"))
bot = p.chat("Carnet", key="ateliers", store=historique)

@bot.on_message
def repondre(turn: p.ChatTurn):
    questions = [m["content"] for m in turn.messages if m["role"] == "user"]
    return " → ".join(questions)
```

`p.chat_store(path)` utilise SQLite, inclus dans Python. Choisissez un fichier
local dans un répertoire existant, accessible en écriture. La première ouverture
crée les tables. Avec `store=None` (par défaut), aucun fichier n’est ouvert et
l’interface reste celle d’une conversation unique.

**Essai sans réseau :** lancez `palier run examples/reactive/chat_history.py`.
Choisissez Lille, puis **Nouvelle conversation** et Lyon avant la fin du calcul.
Recherchez « Lille » et validez par Entrée. Ouvrez la réponse, renommez le fil
et cliquez sur **Brancher**. Demandez « Combien de places encore ? » dans la
branche : la réponse porte sur Lille, pas sur Lyon. Arrêtez puis relancez
Palier : le dernier fil actif s’ouvre, avec les analyses en lecture seule.

- Un nouveau fil est enregistré au premier envoi. Son titre vient de la
  première question ; **Renommer** le remplace. La liste montre les fils par
  activité récente, 24 par page. La recherche porte sur les titres, questions,
  réponses et résumés ; elle ignore la casse, pas les accents. `%` et `_` sont
  littéraux. Titre saisi et recherche : 256 octets UTF-8 chacun.
- **Brancher** copie le préfixe du fil, tour choisi inclus, pas les échanges
  suivants. **Fil d’origine** permet d’y revenir tant que le parent existe.
  La branche peut continuer seule, même après suppression du parent. Les
  décisions gardent leur reçu d’origine, jamais leur bouton de confirmation.
  **Régénérer** remplace la réponse courante : branchez avant de régénérer
  si vous voulez garder les deux pistes.
- Le stockage conserve tous les tours. **Plus anciens** et **Plus récents**
  naviguent par fenêtres de 16. Envoyez depuis la dernière fenêtre ou branchez
  depuis une fenêtre antérieure. Le contexte de `turn.messages` ne dépasse
  jamais 16 tours de la branche active, question en cours comprise.
- Changer de fil libère ses blocs interactifs. La génération continue en
  arrière-plan dans la session ; revenez au fil pour l’arrêter. Les blocs
  quittés ou produits hors écran sont figés avec leur résumé. Jusqu’à quatre
  fils masqués sont gardés en mémoire par session, en plus des vues affichées.
  En cas de concurrence sur un même fil, une écriture périmée est refusée :
  rouvrez-le avant de continuer.

### Identité, reprise et données conservées

**En mode `none`, les visiteurs partagent le même espace local anonyme.**
Pour un historique privé entre utilisateurs, configurez l’authentification
`headers` ou `jwt`. Palier prend l’identifiant authentifié du contexte de
session (`turn.user.id`), jamais une identité du formulaire. Une clé de
widget stable distingue deux assistants. Utilisez des fichiers distincts
si deux applications ne doivent pas partager cet espace.

| Après redémarrage | Ce que le lecteur retrouve |
|---|---|
| Réponse terminée | Texte, sources, noms de fichiers, résumés et décisions, dans l’ordre. |
| Analyse interactive | **Analyse figée**, sans accès au tableau initial ni aux données actuelles. |
| Réponse en cours | Dernier texte enregistré et état `interrupted`. Aucun nouvel appel. |
| Proposition non décidée | `expired`, sans possibilité d’exécution. |
| Commande en cours | `unknown`. Vérifiez le système métier ; aucune relance automatique. |

Une lecture n’interrompt pas un éventuel auteur encore actif dans une autre
session. Ce sont les états prudents de la **copie relue** ; une commande qui
se termine ensuite peut encore apporter son résultat au journal.
Un tour relu n’a plus la capture ni les fichiers pour être régénéré :
posez une nouvelle question ou branchez depuis ce tour.

Le fichier contient du **texte en clair**, y compris titres, questions,
réponses, résumés, noms des fichiers, sources, clés et aperçus des actions.
N’y mettez pas de secret. Palier n’enregistre ni octets des pièces jointes,
ni données Arrow, ni valeurs de `capture`, ni arguments ou fonctions des
commandes, ni progression temporaire. Si votre gestionnaire recopie une
donnée privée dans la réponse, elle devient du texte enregistré. Protégez le
fichier, ses fichiers SQLite voisins et vos sauvegardes. **Supprimer** retire
le fil et ses tours, pas les copies déjà branchées ni le journal des décisions.

### Brancher son propre stockage

`p.ChatStore` est un protocole structurel synchrone. Passez votre objet à
`store=` ; il n’a pas besoin d’hériter de la classe. L’adaptateur est du
code de confiance, appelé sur le fil de session. Bornez ses délais. Chaque
méthode reçoit un `scope` opaque fourni par Palier : utilisez-le dans **toutes**
les clés et jointures, reçus inclus. Traitez une référence étrangère comme
absente (`ValueError`). Les identifiants de fil sont des chaînes de 1 à 64
caractères. Les enregistrements sont des dictionnaires, pas des objets Python
sérialisés par pickle.

| Méthode | Contrat |
|---|---|
| `list_threads(scope, query, *, limit, offset)` | Métadonnées les plus récentes d’abord, sans tours. Recherche littérale paramétrée. |
| `load(scope, thread, *, limit, offset)` | Métadonnées et `turns` en ordre chronologique. Comptez depuis la fin ; `limit=0` ne charge que les métadonnées. |
| `create(scope, *, parent=None, through=None)` | Retourne un nouvel identifiant, version initiale 0. Si les deux options sont présentes, copiez en une transaction jusqu’au `run` indiqué ; réutilisez les références aux reçus. |
| `rename(scope, thread, title)` | Met à jour titre et activité. |
| `delete(scope, thread)` | Retire le fil, détache les enfants, expire les offres non décidées. Laisse les écritures acceptées se terminer. |
| `save(scope, thread, version, turn)` | Comparez la version, ajoutez ou remplacez le dernier tour de même identité logique, inscrivez les nouveaux reçus sans écraser les anciens. Transaction atomique ; retournez la nouvelle version. |
| `decide(scope, proposal_id, previous, status)` | Transition conditionnelle atomique du journal indépendant. En cas de conflit, levez une exception. Validez `running` durablement **avant** de rendre la main. |

Métadonnées : `id, title, created, updated, parent, fork, version` (dates en
nanosecondes Unix dans SQLite). Tour : `turn, run, question, status, files,
sources, parts` ; à la lecture, ajoutez `pos` (première position : 1).
`files` contient des noms ; une source a `label, detail, url`. Chaque partie
contient soit `text`, soit `summary`, soit `proposal_id, label, title, detail,
tone, key, status` après jointure au journal. N’enregistrez pas le drapeau
de projection `historical` comme une autorisation de rejouer le tour. Le
[backend SQLite](../../python/palier/chat_store.py) sert d’exemple complet.

## Capturer le contexte au clic

```python
import palier as p

region = p.select("Région", ["Nord", "Sud"])
assistant = p.chat(
    "Analyse", key="analyse", placeholder="Votre question…",
    suggestions=["Quel périmètre est utilisé ?"], attachments=True,
    max_bytes=2 * 1024**2, height=400, timeout=60,
)

@assistant.on_message(capture={"region": region})
async def repondre(turn: p.ChatTurn, region: str):
    yield f"**Périmètre : {region}**\n\n"
    yield f"Vous avez joint {len(turn.files)} fichier(s)."
```

- Donnez une `key` distincte et stable à chaque conversation (par défaut `"chat"`).
  Remonter la même clé dans la session retrouve ses échanges. `height` borne la
  hauteur du journal, en pixels, sans faire défiler la saisie. `span` fonctionne
  dans une grille.
- La saisie accepte **Entrée** pour envoyer et **Maj + Entrée** pour une nouvelle
  ligne. Une suggestion emprunte le même chemin que l’envoi. Un contexte en attente
  ou en erreur désactive l’envoi sans empêcher la rédaction.
- `capture` lit les signaux au moment où le serveur accepte la question. Les
  changements de filtres ne relancent jamais le fournisseur.
- **Régénérer** remplace seulement la dernière réponse, avec les filtres et fichiers
  du tour initial. Pour interroger la nouvelle région, envoyez une autre question.
  **Effacer** interrompt la génération et change l’identifiant de conversation.

### Sélections, dates et montants SQL

`capture` conserve les types Python : `date`, `datetime`, `Decimal` et
`p.Selection`, en plus des scalaires JSON, listes, tuples et dictionnaires à
clés texte. Une plage de dates reste un tuple, une sélection vide garde sa
politique `empty` et un montant décimal ne passe pas par un flottant. Chaque
tentative obtient sa propre copie.

Le contexte encodé est limité à **8 Kio au total**, avec au plus 12 niveaux
d’imbrication. Capturez une mesure, pas le tableau ou le plan SQL. Les nombres
doivent être finis. Une valeur incompatible ou un contexte trop volumineux
désactive l’envoi avec un message distinct du chargement des données.

Pour l’essayer avec l’option `duckdb`, lancez
`palier run examples/reactive/chat_sales.py`. Cliquez sur **North**, envoyez la
question, puis fixez le début de la période au 10 janvier. **Régénérer** reprend
le total de janvier (**1 500,30 €**) ; une nouvelle question donne **300,20 €**.
Les données sont fictives et la base tourne en mémoire.

## Répondre

Un seul gestionnaire par conversation. Utilisez `def` pour un SDK bloquant ou
`async def` pour une API asynchrone. Retournez un texte, un bloc ou
une proposition, ou utilisez `yield` pour les alterner. Pour le texte, envoyez
des **fragments successifs**, jamais la réponse cumulée. La création et la lecture
d’un générateur synchrone se font sur le même thread du pool chat, séparé du pool
SQL et des requêtes applicatives. Ne mettez pas d’appel bloquant dans un `async def`.

| Champ | Contenu |
|---|---|
| `turn.text` | Question courante. |
| `turn.messages` | Historique immuable, incluant la question courante **une seule fois**. |
| `turn.files` | Tuple de `p.UploadedFile` du tour courant : `.name`, `.type`, `.size`, `.read()`. |
| `turn.user` | Identité de la session. |
| `turn.cancel_token` | `.cancelled`, `.raise_if_cancelled()`, `.wait(secondes)` pour une attente synchrone interruptible. |

L’historique sépare `role`, `content`, `status` et, le cas échéant,
`summaries` et `actions`.
Les [adaptateurs facultatifs](#brancher-un-fournisseur-ia-ou-un-flux-ag-ui)
permettent de transmettre ces informations sans recopier la conversation entière.
Une réponse interrompue après du texte reste marquée `interrupted`. Une erreur
ou un arrêt sans texte laisse une trace visible mais exclut la paire du prochain
appel, sauf si des décisions sont à conserver : le texte de la réponse est
alors vide, avec ses reçus dans `actions`. Palier n’envoie automatiquement ni données, ni pièces jointes à un modèle.

Les adaptateurs OpenAI distinguent un échec (`failed`), une réponse incomplète
(`incomplete`) et un refus (`refused`), même si le flux se termine sans lever
d’exception. Le fragment déjà reçu reste identifiable dans le fil, mais n’est
pas renvoyé comme réponse validée au tour suivant. Le diagnostic affiché est
local : il ne reprend pas le détail brut de l’erreur du fournisseur.

**Arrêter** coupe la publication du tour, sans arrêter le dashboard. La limite
`timeout` vaut 120 secondes par défaut. L’arrêt d’une fonction bloquante est
coopératif : configurez aussi des délais côté client et transmettez l’annulation
quand le fournisseur le permet. Une reconnexion à la session vivante reprend le
texte sans relancer la fonction. Après la perte du processus, seul un
[historique configuré](#conserver-et-brancher-des-conversations) est disponible.

## Brancher un fournisseur IA ou un flux AG-UI

`from palier import chat_adapters as a` donne accès aux adaptateurs. Palier
n’installe ni n’importe de SDK IA, ne crée aucun client et ne choisit pas de
modèle. L’application ouvre le flux et décide des données à transmettre.

**Essai local, sans clé ni réseau externe** (avec l’option `palier[data]` pour
le graphique) :

```sh
palier run examples/reactive/chat_integrations.py
```

Choisissez **Analyser les retards** à Lille, puis cliquez sur la barre North.
Le XLSX de la réponse contient L01 et L03. **Appliquer** est nécessaire pour
modifier l’entrepôt suivi. Envoyez ensuite « Tester un outil interdit » :
la demande de suppression est refusée avant tout appel. Le
[script](../../examples/reactive/chat_integrations.py) produit lui-même des lignes
SSE, y compris les arguments d’outils découpés en plusieurs événements.

### Historique et texte en flux

| Format | Préparer la requête | Lire les fragments de réponse |
|---|---|---|
| OpenAI | `a.openai_messages(turn.messages, system="…")` : messages `role/content` | `stream_openai` ou `astream_openai` : Chat Completions ou Responses |
| Anthropic | `a.anthropic_messages(turn.messages)` : rôles consécutifs fusionnés ; passez le système séparément | `stream_anthropic` ou `astream_anthropic` : gestionnaire de contexte, `text_stream` ou événements de texte |
| Gemini | `a.gemini_contents(turn.messages)` : rôles `user/model`, parties `text` | `stream_gemini` ou `astream_gemini` : texte du premier candidat ou champ `text` |

La question courante est déjà présente. Les fonctions produisent de nouveaux
dictionnaires, sans modifier `turn.messages`. Elles signalent les réponses
interrompues, omettent les messages vides et joignent par défaut les résumés
et les décisions, y compris ceux d’une régénération. Les reçus ne comportent
que `label`, `key` et `status`, jamais les arguments ou l’aperçu. Passez
`include_summaries=False` ou `include_actions=False` pour les exclure.

`context=` ajoute des **données au niveau utilisateur**, pas des instructions
système. Il accepte du texte ou un dictionnaire à clés texte. Vous pouvez
transmettre directement les valeurs choisies dans `capture=`, par exemple
`context={"periode": periode, "ca": ca, "regions": regions}`. Les trois
adaptateurs convertissent les dates et heures (`date`, `datetime`) en texte
ISO 8601, les `Decimal` finis en texte sans exposant ni perte de précision
et les `p.Selection` en objets comme `{"keys": ["Sud"], "empty": "none"}`.

Le contexte est limité à 8 Kio UTF-8 après conversion et à 32 niveaux.
Les nombres non finis, fichiers, tableaux Arrow et sources de données vivantes
sont refusés. Aucune valeur capturée ne part automatiquement. Le texte,
les résumés et les champs que vous choisissez peuvent être sensibles.

Exemple autonome avec des fragments simulés. Pour un vrai client, remplacez
`ouvrir_flux` par votre fonction qui reçoit les messages et renvoie le flux
du SDK, sans ajouter une deuxième fois `turn.text` :

```python
import palier as p
from palier import chat_adapters as a

bot = p.chat("Assistant")

def ouvrir_flux(messages):
    for morceau in ("Vous demandez : ", messages[-1]["content"]):
        yield {"type": "response.output_text.delta", "delta": morceau}

@bot.on_message
def repondre(turn):
    messages = a.openai_messages(turn.messages, system="Réponds en français.")
    yield from a.stream_openai(ouvrir_flux(messages), turn)
```

Pour un flux asynchrone, utilisez dans un gestionnaire `async def` :

```python
async for morceau in a.astream_openai(flux, turn):
    yield morceau
```

Les lecteurs transmettent uniquement les fragments de texte non vides,
sans réémettre le texte cumulé, les statistiques ou les fragments d’outils.
Ils vérifient l’annulation avant et après chaque lecture et ferment le flux
à la fin, sur erreur ou sur arrêt. Avec un SDK synchrone, une lecture réseau
bloquée doit rendre la main : prévoyez un délai de lecture côté client.

### SSE et liste d’outils autorisés

`a.iter_sse(lignes, cancel_token=turn.cancel_token)` et `a.aiter_sse(...)`
acceptent des **lignes** de texte ou d’octets UTF-8, avec ou sans fin LF/CRLF,
pas des paquets TCP arbitraires. Ils produisent des dictionnaires
`{"event": "message", "data": "...", "id": "..."}`. Les champs `data` d’un
même événement sont joints par un saut de ligne. L’identifiant persiste
jusqu’au suivant. Les commentaires sont ignorés, `data: [DONE]` clôt le flux,
une fin normale livre les dernières données et un arrêt les abandonne.
La limite `max_event_bytes=262_144` inclut les noms de champs, les commentaires
et un LF entre lignes, pas la ligne vide de séparation.

`a.bridge_agui(events, turn, tools=..., custom=...)` et `a.abridge_agui(...)`
acceptent ces enregistrements (un objet JSON par événement), des dictionnaires
AG-UI déjà décodés ou des objets à attributs. Exemple de branchement synchrone
avec une fonction `lignes_locales()` fournie par l’application :

```python
def citer(turn, value):
    if value == "ventes":
        turn.source("Registre des ventes")

def expliquer(turn, args):
    if args != {"indicateur": "ca"}:
        raise ValueError("Indicateur non autorisé")
    return "Le CA correspond aux commandes facturées."

@bot.on_message
def repondre(turn):
    events = a.iter_sse(lignes_locales(), cancel_token=turn.cancel_token)
    yield from a.bridge_agui(events, turn, tools={"expliquer": expliquer},
                             custom={"citation": citer})
```

- Les étapes mettent à jour `turn.status`. Les événements d’état, les
  instantanés de messages et les données brutes ne remplacent jamais le
  contexte Palier.
- Un outil n’est appelé qu’à la réception de `TOOL_CALL_END`, avec un objet
  JSON validé. Sans fragment d’arguments ou si tous les fragments sont vides,
  il reçoit `{}`. Des espaces seuls ne sont pas un objet JSON valide.
  Limites par défaut : `max_tool_calls=16` sur le flux,
  `max_args_bytes=65_536` par appel. Les fragments peuvent être entrelacés
  si les identifiants sont distincts. Un événement `CUSTOM` utilise une
  liste séparée et transmet sa valeur au gestionnaire local.
- Un nom absent des listes, un appel incomplet, répété ou mal ordonné, un
  dépassement, un JSON non objet, ambigu ou non fini lèvent `ValueError`.
  `RUN_ERROR` lève `a.AGUIError` sans transmettre le diagnostic distant.
  Sans traitement explicite par l’application, le tour passe à `failed`.
- Un gestionnaire local peut renvoyer ou émettre du texte, `turn.block(...)`
  ou `turn.propose(...)`, ou appeler `turn.status` et `turn.source`. La
  variante asynchrone accepte aussi les coroutines et générateurs asynchrones.
  **Validez les champs, le périmètre et les droits dans votre application.**
  N’exécutez pas une écriture dans l’outil : proposez une commande, puis
  revérifiez les droits lors de la confirmation. Le flux ne fournit ni code
  exécutable, ni fonction de rendu, ni autorisation de commande.

## Insérer un graphique et sa table dans la réponse

```python
import palier as p
import pyarrow as pa

mois = p.select("Mois", ["Mars", "Avril"])
bot = p.chat("Ventes", key="ventes")

@bot.block
def bilan(ventes: p.ChatSnapshot) -> None:
    donnees = p.data(ventes)
    regions = p.bar(donnees, x="region", y="ca", select="region", key="regions")
    detail = regions.filtered
    p.metric("CA retenu", detail.sum("ca"), format="EUR")
    lignes = p.table(detail, row_key="id", key="lignes")
    p.download("Exporter les lignes", data=lignes.filtered, format="xlsx")

@bot.on_message(capture={"periode": mois})
def repondre(turn: p.ChatTurn, periode: str):
    turn.status("Lecture du registre…")
    ca = [400, 300, 150] if periode == "Mars" else [240, 570, 190]
    lignes = pa.table({"id": [1, 2, 3], "region": ["Nord", "Sud", "Nord"], "ca": ca})
    yield f"**{periode}** · Cliquez sur une région pour afficher ses ventes."
    yield turn.block(bilan, ventes=turn.snapshot(lignes), summary=f"{periode} : {sum(ca)} €")
    turn.source("Journal des ventes", detail=f"{periode} · données fictives")
```

1. `p.chat` renvoie un `p.ChatView`. Enregistrez une fonction synchrone avec
   `@bot.block`. Passez **la fonction**, pas son résultat, à `turn.block`.
   Les arguments du rendu sont nommés ; `summary` est réservé au journal.
2. Dans le gestionnaire, `turn.snapshot(table)` copie une table ou un lot Arrow,
   ou un DataFrame pandas/Polars déjà matérialisé. Passez ce `p.ChatSnapshot`
   directement en argument du bloc du même tour. Les autres arguments suivent
   les types de `capture`. Un `Dataset`, un `Warehouse`, un `LazyFrame` ou un
   signal vivant ne sont pas des instantanés.
3. `turn.block(...)` renvoie un `p.ChatBlock` à retourner ou à émettre avec
   `yield`. Palier réserve sa place dans le texte et monte le rendu sur le
   thread de session. Dans le rendu, utilisez `p.data(ventes)`, puis les
   composants habituels : `p.grid`, `p.metrics`, `p.analysis`, `p.tabs`, `@p.view`,
   ou encore `p.line` et `p.area` avec `select=` et `.filtered`.
4. Chaque instance a ses propres clés, sélections et groupes de zoom. Un bloc
   ne lit ni ne modifie les signaux du dashboard. Formulaires, survol lié et
   téléchargements ciblent uniquement les objets locaux. Il s’agit d’un contrat
   de composition, pas d’une sandbox pour exécuter du Python non fiable.

Le résumé (2 048 octets UTF-8 maximum) sert à l’affichage figé et à l’export.
Dans l’historique, les résumés non vides forment le tuple facultatif
`message["summaries"]`, distinct de `content`. **Les données Arrow n’entrent
jamais dans `turn.messages`.** Un filtre interne ne réécrit pas le résumé.

Jusqu’à huit blocs par réponse, 8 Kio d’arguments ordinaires par bloc et
8 Mio d’arguments cumulés par réponse, instantanés compris. La session conserve
au plus cinq blocs interactifs et 16 Mio d’arguments vivants, toutes conversations
confondues. Au premier seuil dépassé, le plus ancien est démonté. Son résumé
reste visible sous **Analyse figée**, sans relire des données plus récentes.
Ces budgets ne plafonnent pas la mémoire de calcul de votre fonction.

## Signaler la progression et citer une source

Appelez ces méthodes directement, **sans** `yield` ni `await` :

| Appel | Rendu et limites |
|---|---|
| `turn.status("Calcul du total…")` | La dernière indication remplace la précédente, jusqu’à la fin, l’arrêt ou l’échec. 512 octets. |
| `turn.source("Ventes", detail="Mars 2026", url="https://example.org/ventes")` | Citation sous la réponse, dans l’ordre des appels. Huit maximum. Libellé : 256 octets, détail facultatif : 1 024, URL facultative : 2 048. |

Libellés, détails et statuts sont du texte simple sur une ligne, compté en
octets UTF-8. Les liens doivent être absolus, HTTP ou HTTPS, sans identifiants,
en ASCII (encodez les caractères spéciaux dans l’URL). Aucune image n’est
chargée. Un appel invalide lève `ValueError`. Ni progression ni provenance ne
modifient la révision du dashboard ou le contenu transmis dans `turn.messages`.

## Proposer une action

La proposition fige ses arguments, pas les lectures effectuées plus tard par la commande. Si le lecteur change de formule entre le devis et sa confirmation, une requête peut désormais viser une autre formule. Transmettez la référence et la version du devis dans les arguments, puis vérifiez-les à la source avant de débiter. Refusez la confirmation en cas de divergence.

Le gestionnaire propose, **le lecteur décide**. Déclarez une commande sur le
dashboard, hors des blocs de réponse. Utilisez `return turn.propose(...)` pour
une carte seule ou `yield` pour la placer entre deux passages de la réponse.
Aucun appel à la commande ni aucune attente de confirmation dans le fournisseur.

```python
import palier as p

region = p.state("France")
p.select("Périmètre", ["France", "Nord", "Sud"], bind=region)
bot = p.chat("Assistant")

@p.command
def filtrer(valeur: str):
    region.set(valeur)

@bot.on_message(capture={"avant": region})
def repondre(turn: p.ChatTurn, avant: str):
    yield "Je peux afficher les ateliers du Nord."
    yield turn.propose("Afficher le Nord", command=filtrer, args=("Nord",),
                       title="Périmètre du dashboard", detail={"Au départ": avant, "Cible": "Nord"},
                       key="filtre")
```

`turn.propose(label, *, command, args=(), title="", detail="", tone="default", key=None)`
renvoie un `p.ChatProposal` lié à cette tentative. Les boutons **Appliquer** et
**Refuser** deviennent disponibles à la fin d’une réponse réussie. Refuser ne
déclenche pas la commande. Pendant l’exécution, vous pouvez poursuivre la conversation.

- `command` : une `@p.command` de la session, synchrone ou asynchrone, avec
  éventuellement `invalidates=[...]`. Ne l’appelez pas dans le gestionnaire.
  `args` est un **tuple** de valeurs, par exemple `args=(42,)`, pas de signaux.
  Palier vérifie la signature et fige les arguments côté serveur avec les types
  de `capture` (8 Kio). Le navigateur ne reçoit ni les arguments ni la commande.
- `label` et `title` : 256 octets UTF-8 chacun. `detail` : texte ou jusqu’à 12
  paires nom/valeur (128/512 octets par paire, 2 048 au total). Valeurs admises :
  texte, nombre fini, booléen, date, horodatage ou `None`. Le rendu est en texte
  simple. **Ces champs sont visibles et exportables** : ne les utilisez pas pour
  transmettre des secrets. `tone="danger"` distingue une opération sensible.
- `key` : texte non vide de 128 octets maximum, unique dans le tour. Donnez une
  clé stable à chaque opération si les propositions peuvent changer d’ordre.
  Sans clé, l’identité est la position parmi les propositions, pas dans le texte.
  Huit propositions distinctes au maximum par tour, tentatives confondues.

| État de la carte | Signification |
|---|---|
| `proposed` | Le lecteur n’a pas encore décidé. |
| `rejected` | Le lecteur a refusé. |
| `expired` | La cible a disparu, la réponse a échoué, a été interrompue, remplacée ou effacée avant la décision. |
| `running` | La confirmation est acceptée. Une seconde confirmation est refusée. |
| `done` | La commande a réussi et la mise à jour réactive a abouti. |
| `failed` | La commande a signalé un échec. Le détail de l’exception n’est pas publié dans la carte. |
| `unknown` | Le résultat n’est pas certain (délai, perte de connexion à un service, panne du moteur…). Vérifiez le système métier avant toute nouvelle opération. |

Si une autre session termine la commande après l’ouverture du fil, cliquez de
nouveau sur ce même fil pour actualiser les reçus historiques. Cette lecture ne
réactive aucun bouton et n’exécute pas la commande.

**Régénérer** expire les propositions sans décision. À clé identique, la réponse
retrouve le reçu et l’aperçu d’origine, même si le fournisseur génère un autre
texte. Les reçus omis restent en fin de réponse. **Effacer** retire les échanges,
pas les effets et ne fait pas réapparaître les décisions dans une nouvelle
conversation. Aucune de ces opérations ne relance ou n’annule une commande acceptée.

Au prochain appel, `message.get("actions", ())` donne un tuple de reçus immuables,
par exemple `({"label": "Afficher le Nord", "key": "filtre", "status": "done"},)`.
Ils sont séparés du texte, sans arguments, identifiants techniques, résultat brut
ou aperçu. En cas de régénération, le dernier message utilisateur porte les reçus
connus à cet instant. Pour un nouvel envoi, ils figurent sur la réponse concernée.

**Écritures métier.** Vérifiez les droits et les préconditions dans votre
commande, y compris si vous les avez vérifiés avant de proposer. Palier attribue
à chaque proposition un `ctx.intent_id` stable. En base, enregistrez-le avec une
contrainte d’unicité **dans la transaction de l’écriture**. Une nouvelle question
peut créer un autre identifiant : vérifiez aussi l’état du dossier. La démo
utilise un registre en mémoire. Le journal de session accepte 1 024 propositions,
puis refuse les nouvelles plutôt que d’oublier des reçus. Sans `store=`, ce
journal disparaît avec la session. Avec SQLite, `chat_actions` conserve le
dernier état enregistré de chaque reçu. Ce n’est pas une transaction distribuée
avec votre application : la contrainte d’unicité reste nécessaire.

## Fichiers et limites

- Les fichiers sont désactivés par défaut. Avec `attachments=True`, acceptez au
  maximum quatre fichiers par question. `max_bytes` limite leur taille **cumulée**
  à 8 Mio par défaut et au maximum. Le type et le nom viennent du navigateur :
  vérifiez le contenu dans l’application avant de le traiter.
- Le navigateur ne vide le brouillon qu’à l’acceptation de son propre envoi.
  Si la vue change pendant le transfert, vérifiez la question et envoyez-la de
  nouveau. Si la connexion se coupe avant la confirmation, vérifiez l’historique
  avant de réessayer : la question a pu être acceptée. L’application garde les
  octets du dernier tour pour la régénération
  et une zone d’attente bornée pour l’envoi suivant. Aucun octet de fichier ne
  part dans le journal affiché, l’export ou la sauvegarde des filtres.
- Quatre widgets de chat par session, seize tours par fenêtre, huit suggestions,
  8 Kio par question, 128 Kio de texte par réponse.

## Lecture et export

Le rendu affiche le texte en cours puis interprète les lignes terminées : titres,
listes, citations, séparateurs, tableaux, code et liens HTTP(S). Le HTML reste du texte.
Les images Markdown sont remplacées par leur texte alternatif. Une ligne très
longue ou un excès de lignes reste lisible en texte brut.

**Exporter** télécharge une copie HTML locale de la fenêtre affichée de la
branche active, sans les autres fils, code exécutable ni commandes. Les noms des fichiers et les textes affichés peuvent
être confidentiels. Les blocs interactifs sont représentés par leur résumé.
Les sources, les aperçus et l’état des propositions au moment de l’export
sont conservés sans boutons ni identifiants. Les messages d’avancement et les
tables ne le sont pas. Pour les données, utilisez l’export CSV ou XLSX de la table du bloc.
La commande `palier export html` démarre une session neuve : elle indique
l’emplacement de la conversation, sans solliciter un modèle, ouvrir le stockage
ni lire une session en cours.

Le [contrat technique](CHAT_ARCHITECTURE.md) décrit le protocole et les tests de reprise.
